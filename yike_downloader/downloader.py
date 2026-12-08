from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Protocol
from urllib.parse import urlparse

from requests.adapters import HTTPAdapter
from tqdm import tqdm
from urllib3.util.retry import Retry

from yike_downloader.api import (
    ApiError,
    BaiduSafeSession,
    DEFAULT_USER_AGENT,
    RATE_LIMIT_ERRNOS,
    RateLimitError,
    is_baidu_cookie_host,
)
from yike_downloader.linker import apply_mtime, link_or_copy, plan_file_targets
from yike_downloader.reporter import FailureDetail, RunSummary
from yike_downloader.store import StateStore, WorkItem

_HEX_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")


class DownloadLinkProvider(Protocol):
    def get_download_link(self, fsid: int) -> str: ...


class _CancelledError(Exception):
    """Internal cooperative cancellation signal on KeyboardInterrupt."""


@dataclass
class _PlannedTask:
    item: WorkItem
    targets: list[Path]


@dataclass
class _TaskOutcome:
    kind: str  # 'downloaded' | 'skipped' | 'failed' | 'cancelled'
    bytes_downloaded: int = 0
    failure: FailureDetail | None = None


def calculate_md5(filepath: Path, chunk_size: int = 1024 * 512) -> str:
    digest = hashlib.md5()
    with open(filepath, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _is_poisoned_json_part(part_path: Path, current_size: int) -> bool:
    if current_size <= 0:
        return False
    try:
        with open(part_path, "rb") as f:
            raw = f.read(64).lstrip()
    except OSError:
        return False
    return raw.startswith(b'{"errno"') or raw.startswith(b'{"error')


class DownloadEngine:
    def __init__(
        self,
        store: StateStore,
        api: DownloadLinkProvider,
        output_dir: Path,
        workers: int = 16,
        max_retries: int = 3,
        chunk_size: int = 1024 * 512,
        timeout: float = 60.0,
        retry_backoff: float = 0.3,
        rate_limit_cooldowns: tuple[float, ...] = (15.0, 30.0, 60.0, 90.0, 120.0, 180.0),
        show_progress: bool = True,
        logger: logging.Logger | None = None,
    ) -> None:
        self.store = store
        self.api = api
        self.output_dir = output_dir
        self.workers = max(1, int(workers))
        self.max_retries = max(1, int(max_retries))
        self.chunk_size = max(16384, int(chunk_size))
        self.timeout = timeout
        self.retry_backoff = retry_backoff
        self.rate_limit_cooldowns = tuple(rate_limit_cooldowns) or (15.0, 30.0, 60.0)
        self.show_progress = show_progress
        self.logger = logger or logging.getLogger(__name__)
        self._cancel_event = threading.Event()
        self._rl_lock = threading.Lock()
        self._rl_resume_at: float = 0.0
        self._api_host = str(getattr(self.api, "api_host", "") or "").lower()

        self._session = self._build_session()

        get_hdrs = getattr(self.api, "get_download_headers", None)
        if callable(get_hdrs):
            self._base_headers: dict[str, str] = dict(get_hdrs())
        else:
            self._base_headers = {"User-Agent": DEFAULT_USER_AGENT}

    def _build_session(self) -> BaiduSafeSession:
        session = BaiduSafeSession()
        pool_sz = max(16, self.workers * 2)
        retry = Retry(
            total=2,
            backoff_factor=0.3,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
        )
        adapter = HTTPAdapter(pool_connections=pool_sz, pool_maxsize=pool_sz, max_retries=retry)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        return session

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> DownloadEngine:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _headers_for_url(self, url: str) -> dict[str, str]:
        headers = dict(self._base_headers)
        target_host = (urlparse(url).hostname or "").lower()
        if not is_baidu_cookie_host(target_host, allowed_custom_host=self._api_host):
            headers.pop("Cookie", None)
        return headers

    def _plan_tasks(
        self,
        mode: str,
        album_titles: list[str] | None,
        retry_failed_only: bool,
        limit: int,
    ) -> list[_PlannedTask]:
        all_scope_items = self.store.query_work_items(
            mode=mode,
            album_titles=album_titles,
            retry_failed_only=False,
            limit=0,
        )
        allocated_slots: dict[Path, int] = {}
        targets_by_fsid: dict[int, list[Path]] = {}
        for item in sorted(all_scope_items, key=lambda x: x.fsid):
            targets_by_fsid[item.fsid] = plan_file_targets(
                item,
                item.album_folders,
                self.output_dir,
                mode=mode,
                allocated_slots=allocated_slots,
            )

        selected_items = self.store.query_work_items(
            mode=mode,
            album_titles=album_titles,
            retry_failed_only=retry_failed_only,
            limit=limit,
        )
        planned: list[_PlannedTask] = []
        for item in selected_items:
            targets = targets_by_fsid.get(item.fsid) or []
            if targets:
                planned.append(_PlannedTask(item=item, targets=targets))
        return planned

    def _find_verified_local_source(self, item: WorkItem, targets: list[Path]) -> Path | None:
        candidates: list[Path] = []
        if item.primary_local_path:
            candidates.append(self.output_dir / item.primary_local_path)
        for t in targets:
            if t not in candidates:
                candidates.append(t)

        has_valid_md5 = bool(_HEX_MD5_RE.match(item.md5))
        for cand in candidates:
            if not cand.exists() or not cand.is_file():
                continue
            try:
                st_size = cand.stat().st_size
            except OSError:
                continue

            if item.size > 0 and st_size != item.size:
                continue
            if st_size == 0 and item.size == 0 and not has_valid_md5:
                continue

            if item.status == "done" and item.size > 0 and st_size == item.size:
                return cand

            if has_valid_md5:
                try:
                    if calculate_md5(cand, self.chunk_size).lower() == item.md5.lower():
                        return cand
                except OSError:
                    continue
            elif item.size > 0 and st_size == item.size:
                return cand

        return None

    def _sync_secondary_views(self, source: Path, targets: list[Path], capture_ts: int | None) -> None:
        apply_mtime(source, capture_ts)
        for target in targets:
            if target == source:
                continue
            link_or_copy(source, target, capture_ts=capture_ts)

    def _record_done(self, item: WorkItem, primary_target: Path) -> None:
        try:
            rel = primary_target.relative_to(self.output_dir).as_posix()
        except ValueError:
            rel = str(primary_target)
        self.store.mark_done(item.fsid, rel)

    def _resolve_dlink(self, fsid: int, fallback_cached_dlink: str | None) -> tuple[str, bool]:
        """Prefer multi-channel file/v2 & file/v1 download; fall back to album cached_dlink if available."""
        try:
            return self.api.get_download_link(fsid), False
        except RateLimitError:
            if fallback_cached_dlink:
                return fallback_cached_dlink, True
            raise
        except Exception:
            if fallback_cached_dlink:
                return fallback_cached_dlink, True
            raise

    def _wait_for_rate_limit_cooldown(self, rl_round: int, err: RateLimitError) -> bool:
        """Coordinates a single global cooldown pause across all worker threads. Returns False if cancelled."""
        delay = self.rate_limit_cooldowns[min(rl_round, len(self.rate_limit_cooldowns) - 1)]
        with self._rl_lock:
            now = time.monotonic()
            if self._rl_resume_at <= now + 0.02:
                self._rl_resume_at = now + delay
                self.logger.warning(
                    "触发一刻相册全局频控 (errno=%s)，所有线程暂停冷却 %.1f 秒后自动恢复...",
                    err.errno,
                    delay,
                )
            wait_sec = max(0.0, self._rl_resume_at - now)
        if wait_sec > 0 and self._cancel_event.wait(wait_sec):
            return False
        reset_fn = getattr(self.api, "reset_channel_cooldowns", None)
        if callable(reset_fn):
            reset_fn()
        return not self._cancel_event.is_set()

    def _stream_to_part(self, url: str, part_path: Path, expected_size: int) -> tuple[int, int]:
        if self._cancel_event.is_set():
            raise _CancelledError()

        offset = 0
        if part_path.exists():
            current = part_path.stat().st_size
            if _is_poisoned_json_part(part_path, current):
                part_path.unlink(missing_ok=True)
            elif expected_size > 0 and current > expected_size:
                part_path.unlink(missing_ok=True)
            elif expected_size > 0 and current == expected_size:
                return 200, 0
            else:
                offset = current

        headers = self._headers_for_url(url)
        if offset > 0:
            headers["Range"] = f"bytes={offset}-"

        with self._session.get(url, headers=headers, stream=True, timeout=self.timeout) as resp:
            if resp.status_code in (401, 403, 410, 416):
                return resp.status_code, 0
            resp.raise_for_status()

            # Guard against Baidu HTTP 200 JSON error responses (e.g. {"errno":50000,...})
            # so we NEVER write JSON error payloads into .part!
            ctype = (resp.headers.get("Content-Type") or "").lower()
            clen_raw = resp.headers.get("Content-Length")
            clen = int(clen_raw) if (clen_raw and clen_raw.isdigit()) else -1
            if "application/json" in ctype and (clen < 0 or clen <= 4096):
                raw_text = resp.content[:4096].decode("utf-8", errors="replace").strip()
                try:
                    err_obj = json.loads(raw_text)
                except ValueError:
                    err_obj = None
                if isinstance(err_obj, dict) and ("errno" in err_obj or "error_code" in err_obj):
                    err_code = err_obj.get("errno", err_obj.get("error_code"))
                    errno_int = err_code if isinstance(err_code, int) else None
                    if errno_int in RATE_LIMIT_ERRNOS:
                        raise RateLimitError(
                            f"下载接口返回频控 JSON (errno={err_code}): {raw_text}",
                            errno=errno_int,
                        )
                    raise ApiError(
                        f"下载接口返回错误 JSON (errno={err_code}): {raw_text}",
                        errno=errno_int,
                    )

            if offset > 0 and resp.status_code == 206:
                mode = "ab"
            else:
                mode = "wb"

            written = 0
            part_path.parent.mkdir(parents=True, exist_ok=True)
            with open(part_path, mode) as f:
                for chunk in resp.iter_content(chunk_size=self.chunk_size):
                    if chunk:
                        f.write(chunk)
                        written += len(chunk)
                    if self._cancel_event.is_set():
                        f.flush()
                        raise _CancelledError()
            return resp.status_code, written

    def _execute_task(self, task: _PlannedTask) -> _TaskOutcome:
        if self._cancel_event.is_set():
            return _TaskOutcome(kind="cancelled")

        item = task.item
        targets = task.targets
        primary_target = targets[0]

        existing_src = self._find_verified_local_source(item, targets)
        if existing_src is not None:
            try:
                self._sync_secondary_views(existing_src, targets, item.capture_ts)
                recorded_path = (self.output_dir / item.primary_local_path) if item.primary_local_path else None
                if (
                    item.status != "done"
                    or recorded_path is None
                    or not recorded_path.exists()
                    or recorded_path != primary_target
                ):
                    self._record_done(item, primary_target)
                return _TaskOutcome(kind="skipped")
            except Exception as exc:
                if self._cancel_event.is_set():
                    return _TaskOutcome(kind="cancelled")
                self.logger.warning("同步硬链接视图失败 (%s): %s，准备重新下载", item.filename, exc)

        part_path = primary_target.parent / f".{primary_target.name}.{item.fsid}.part"
        cached_dlink = item.cached_dlink
        has_valid_md5 = bool(_HEX_MD5_RE.match(item.md5))
        last_error = "未知下载错误"
        total_written = 0

        attempt = 1
        rl_round = 0
        max_rl_rounds = len(self.rate_limit_cooldowns)

        while attempt <= self.max_retries:
            if self._cancel_event.is_set():
                return _TaskOutcome(kind="cancelled", bytes_downloaded=total_written)

            # Respect any active global rate-limit pause before starting a new request
            with self._rl_lock:
                active_wait = max(0.0, self._rl_resume_at - time.monotonic())
            if active_wait > 0 and self._cancel_event.wait(active_wait):
                return _TaskOutcome(kind="cancelled", bytes_downloaded=total_written)

            used_cached = False
            try:
                dlink, used_cached = self._resolve_dlink(item.fsid, cached_dlink)
                status_code, written = self._stream_to_part(dlink, part_path, item.size)
                total_written += written

                if status_code in (401, 403, 410) and used_cached:
                    self.store.clear_cached_dlink(item.fsid)
                    cached_dlink = None
                    dlink = self.api.get_download_link(item.fsid)
                    status_code, written2 = self._stream_to_part(dlink, part_path, item.size)
                    total_written += written2

                if status_code == 416:
                    part_path.unlink(missing_ok=True)
                    status_code, written3 = self._stream_to_part(dlink, part_path, item.size)
                    total_written += written3

                if status_code == 429:
                    raise RateLimitError("下载节点触发频控 (HTTP 429)", errno=429, http_status=429)
                if status_code in (401, 403, 410, 416):
                    raise RuntimeError(f"HTTP {status_code} 下载被拒绝")

                if not part_path.exists():
                    raise RuntimeError("临时文件未生成")

                actual_size = part_path.stat().st_size
                if item.size > 0 and actual_size != item.size:
                    if actual_size > item.size or _is_poisoned_json_part(part_path, actual_size):
                        part_path.unlink(missing_ok=True)
                    raise ValueError(f"文件大小不匹配 (预期 {item.size} 字节, 实际 {actual_size} 字节)")

                if has_valid_md5:
                    actual_md5 = calculate_md5(part_path, self.chunk_size)
                    if actual_md5.lower() != item.md5.lower():
                        part_path.unlink(missing_ok=True)
                        raise ValueError(f"MD5 校验不一致 (预期 {item.md5.lower()}, 实际 {actual_md5.lower()})")

                primary_target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(part_path, primary_target)
                self._sync_secondary_views(primary_target, targets, item.capture_ts)
                self._record_done(item, primary_target)
                return _TaskOutcome(kind="downloaded", bytes_downloaded=total_written)

            except _CancelledError:
                return _TaskOutcome(kind="cancelled", bytes_downloaded=total_written)
            except RateLimitError as exc:
                if self._cancel_event.is_set():
                    return _TaskOutcome(kind="cancelled", bytes_downloaded=total_written)
                last_error = str(exc)
                if used_cached and cached_dlink is not None:
                    cached_dlink = None
                    try:
                        self.store.clear_cached_dlink(item.fsid)
                    except Exception:
                        pass
                if rl_round < max_rl_rounds:
                    if not self._wait_for_rate_limit_cooldown(rl_round, exc):
                        return _TaskOutcome(kind="cancelled", bytes_downloaded=total_written)
                    rl_round += 1
                    continue
                # Exhausted all global rate-limit cooldown rounds
                break
            except Exception as exc:
                if self._cancel_event.is_set():
                    return _TaskOutcome(kind="cancelled", bytes_downloaded=total_written)
                last_error = str(exc)
                if cached_dlink is not None:
                    cached_dlink = None
                    try:
                        self.store.clear_cached_dlink(item.fsid)
                    except Exception:
                        pass
                self.logger.warning(
                    "下载失败 [%d/%d] %s (fsid=%s): %s",
                    attempt,
                    self.max_retries,
                    item.filename,
                    item.fsid,
                    last_error,
                )
                if attempt < self.max_retries and self.retry_backoff > 0:
                    delay = min(self.retry_backoff * (2 ** (attempt - 1)), 5.0)
                    if self._cancel_event.wait(delay):
                        return _TaskOutcome(kind="cancelled", bytes_downloaded=total_written)
                attempt += 1

        if self._cancel_event.is_set():
            return _TaskOutcome(kind="cancelled", bytes_downloaded=total_written)

        self.store.mark_failed(item.fsid, last_error)
        return _TaskOutcome(
            kind="failed",
            bytes_downloaded=total_written,
            failure=FailureDetail(
                filename=item.filename,
                fsid=item.fsid,
                capture_date=item.capture_date,
                albums=list(item.album_titles),
                error=last_error,
            ),
        )

    def run(
        self,
        mode: str = "all",
        album_titles: list[str] | None = None,
        retry_failed_only: bool = False,
        limit: int = 0,
    ) -> RunSummary:
        self._cancel_event.clear()
        tasks = self._plan_tasks(
            mode=mode,
            album_titles=album_titles,
            retry_failed_only=retry_failed_only,
            limit=limit,
        )
        total = len(tasks)
        downloaded = 0
        skipped = 0
        failed = 0
        interrupted = False
        failures: list[FailureDetail] = []
        bytes_acc = 0
        t_start = time.monotonic()

        if total == 0:
            self.logger.info("没有匹配到待处理的文件。")
            return RunSummary(
                mode=mode,
                output_dir=self.output_dir,
                total=0,
                downloaded=0,
                skipped=0,
                failed=0,
            )

        pbar = tqdm(
            total=total,
            desc="一刻相册下载",
            unit="file",
            disable=not self.show_progress,
        )

        executor = ThreadPoolExecutor(max_workers=self.workers)
        future_to_task = {executor.submit(self._execute_task, t): t for t in tasks}
        try:
            for future in as_completed(future_to_task):
                task = future_to_task[future]
                try:
                    outcome = future.result()
                except Exception as exc:
                    if self._cancel_event.is_set():
                        continue
                    err_text = str(exc)
                    self.store.mark_failed(task.item.fsid, err_text)
                    outcome = _TaskOutcome(
                        kind="failed",
                        failure=FailureDetail(
                            filename=task.item.filename,
                            fsid=task.item.fsid,
                            capture_date=task.item.capture_date,
                            albums=list(task.item.album_titles),
                            error=err_text,
                        ),
                    )

                bytes_acc += outcome.bytes_downloaded
                if outcome.kind == "cancelled":
                    continue
                if outcome.kind == "downloaded":
                    downloaded += 1
                elif outcome.kind == "skipped":
                    skipped += 1
                else:
                    failed += 1
                    if outcome.failure is not None:
                        failures.append(outcome.failure)

                pbar.update(1)
                elapsed = max(0.001, time.monotonic() - t_start)
                mb_per_sec = (bytes_acc / (1024 * 1024)) / elapsed
                pbar.set_postfix(
                    ok=downloaded,
                    skip=skipped,
                    fail=failed,
                    speed=f"{mb_per_sec:.2f}MB/s",
                    refresh=False,
                )
        except KeyboardInterrupt:
            interrupted = True
            self._cancel_event.set()
            self.logger.warning("检测到用户中断 (Ctrl+C)，正在安全停止工作线程并保存断点状态...")
            for fut in future_to_task:
                fut.cancel()
            # Closing active sockets unblocks in-flight chunk reads so workers exit promptly
            self._session.close()
        finally:
            # Always wait=True after signalling _cancel_event so no worker thread touches closed SQLite
            executor.shutdown(wait=True, cancel_futures=interrupted)
            pbar.close()

        failures.sort(key=lambda f: (f.capture_date, f.filename, f.fsid))
        return RunSummary(
            mode=mode,
            output_dir=self.output_dir,
            total=total,
            downloaded=downloaded,
            skipped=skipped,
            failed=failed,
            interrupted=interrupted,
            failures=failures,
        )
