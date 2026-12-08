from __future__ import annotations

import argparse
import logging
from pathlib import Path
import sys

from tqdm import tqdm

from yike_downloader.api import ApiError, AuthError, DEFAULT_BASE_URL, YikeApiClient
from yike_downloader.config import ConfigError, load_config
from yike_downloader.downloader import DownloadEngine
from yike_downloader.linker import disambiguate_album_folders
from yike_downloader.reporter import RunSummary, format_summary, write_summary_file
from yike_downloader.store import StateStore


class _SafeTqdmConsoleHandler(logging.StreamHandler):
    """StreamHandler that degrades unencodable GBK chars gracefully and avoids tearing tqdm bars."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            stream = self.stream
            encoding = getattr(stream, "encoding", None) or "utf-8"
            safe_msg = msg.encode(encoding, errors="replace").decode(encoding, errors="replace")
            tqdm.write(safe_msg, file=stream)
            self.flush()
        except Exception:
            self.handleError(record)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="百度一刻相册一键全部下载（时间线 + 相册双视图硬链接零冗余备份）",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="指定配置文件路径（默认优先读取 settings.local.json，其次 settings.json）",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("./photograph"),
        help="下载输出根目录（默认: ./photograph）",
    )
    parser.add_argument(
        "--mode",
        choices=["all", "timeline", "albums"],
        default="all",
        help="下载模式：all=时间线+相册双视图（默认），timeline=仅时间线，albums=仅相册",
    )
    parser.add_argument(
        "--album",
        action="append",
        default=[],
        help="仅同步并下载指定名称的相册（可多次传入，例如 --album 相机 --album 微信）",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=12,
        help="并发下载线程数（默认: 12）",
    )
    parser.add_argument(
        "--qps",
        type=float,
        default=8.0,
        help="向一刻相册申请下载直链的最大请求速率（次/秒，默认: 8.0，0 表示不限速；防 50005 频控）",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=3,
        help="单文件失败最大重试次数（默认: 3）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="限制本次最多处理的文件数量，0 表示不限（适合小批量验证）",
    )
    parser.add_argument(
        "--skip-sync",
        action="store_true",
        help="跳过远端元数据同步，直接基于本地 SQLite 数据库断点续传",
    )
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="仅重新下载数据库中上次失败的文件",
    )
    parser.add_argument(
        "--summary-file",
        type=Path,
        default=None,
        help="指定下载结果总结文件路径（默认: <output>/download_summary.txt）",
    )
    parser.add_argument(
        "--no-progress",
        action="store_true",
        help="禁用终端 tqdm 动态进度条",
    )
    args = parser.parse_args(argv)

    if args.mode == "timeline" and any(a.strip() for a in args.album):
        parser.error("--album 不能与 --mode timeline 同时使用；请改用 --mode albums 或省略 --mode")
    if args.workers < 1:
        parser.error("--workers 必须大于等于 1")
    if args.qps < 0:
        parser.error("--qps 不能为负数")
    if args.retries < 1:
        parser.error("--retries 必须大于等于 1")
    if args.limit < 0:
        parser.error("--limit 不能为负数")
    return args


def _setup_logger(output_dir: Path) -> logging.Logger:
    output_dir.mkdir(parents=True, exist_ok=True)
    log_path = output_dir / "download.log"
    logger = logging.getLogger("yike_downloader")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()

    fmt = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setLevel(logging.INFO)
    fh.setFormatter(fmt)

    sh = _SafeTqdmConsoleHandler(sys.stdout)
    sh.setLevel(logging.INFO)
    sh.setFormatter(fmt)

    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


def _sync_metadata(
    api: YikeApiClient,
    store: StateStore,
    mode: str,
    selected_albums: list[str],
    limit: int,
    logger: logging.Logger,
) -> None:
    logger.info("正在验证一刻相册登录凭证...")
    api.verify_auth()
    logger.info("凭证验证通过，开始同步云端元数据...")

    selected_set = {a.strip() for a in selected_albums if a.strip()}
    sync_timeline = mode in ("all", "timeline") and not selected_set
    sync_albums = mode in ("all", "albums") or bool(selected_set)

    if sync_timeline:
        tl_count = 0
        page_sz = min(100, max(1, limit)) if limit > 0 else 100
        for page in api.iter_timeline_files(limit=page_sz):
            tl_count += store.upsert_timeline_files(page)
            logger.info("已同步时间线元数据: %d 条", tl_count)
            if limit > 0 and tl_count >= limit:
                break

    if sync_albums:
        raw_albums = [a for a in api.iter_albums() if a.get("album_id") is not None]
        existing_folders = {r["album_id"]: r["folder_name"] for r in store.get_all_albums()}
        folder_map = disambiguate_album_folders(raw_albums, existing_folders=existing_folders)
        for alb in raw_albums:
            aid = str(alb["album_id"])
            store.upsert_album(alb, folder_name=folder_map[aid])

        target_albums = [
            alb
            for alb in raw_albums
            if not selected_set or str(alb.get("title") or "").strip() in selected_set
        ]
        if selected_set and not target_albums:
            logger.warning("未找到名称匹配的相册: %s", ", ".join(sorted(selected_set)))

        total_alb_synced = 0
        for idx, alb in enumerate(target_albums, start=1):
            aid = str(alb["album_id"])
            tid = str(alb.get("tid") or "")
            title = str(alb.get("title") or folder_map[aid])

            # Skip empty albums when limit > 0 to speed up quick validation runs
            if limit > 0 and "file_cnt" in alb and int(alb.get("file_cnt") or 0) == 0:
                continue

            alb_count = 0
            for page in api.iter_album_files(album_id=aid, tid=tid):
                added = store.upsert_album_files(aid, page)
                alb_count += added
                total_alb_synced += added
                if limit > 0:
                    # In mode=='all' with limit>0, 1 page per non-empty album suffices to match recent photos;
                    # in mode=='albums' (or --album), stop once cumulative synced files >= limit.
                    if mode == "all" and not selected_set and alb_count >= limit:
                        break
                    if (mode == "albums" or selected_set) and total_alb_synced >= limit:
                        break

            logger.info("[%d/%d] 相册「%s」已同步文件: %d 条", idx, len(target_albums), title, alb_count)
            if limit > 0 and (mode == "albums" or selected_set) and total_alb_synced >= limit:
                break


def run_cli(argv: list[str] | None = None, base_url: str = DEFAULT_BASE_URL) -> int:
    args = parse_args(argv)
    output_dir: Path = args.output.resolve()
    summary_path: Path = (
        args.summary_file.resolve()
        if args.summary_file is not None
        else (output_dir / "download_summary.txt")
    )
    logger = _setup_logger(output_dir)

    try:
        config = load_config(explicit_path=args.config)
    except ConfigError as exc:
        logger.error("配置错误: %s", exc)
        for h in list(logger.handlers):
            logger.removeHandler(h)
            h.close()
        return 2

    logger.info("已加载配置: %s", config.source_path)
    db_path = output_dir / ".state" / "yike.db"

    dlink_interval = (1.0 / args.qps) if (args.qps > 0 and base_url == DEFAULT_BASE_URL) else 0.0

    try:
        with StateStore(db_path) as store, YikeApiClient(
            config=config,
            base_url=base_url,
            pool_maxsize=max(16, args.workers * 2),
            dlink_interval=dlink_interval,
        ) as api:
            try:
                if not args.skip_sync:
                    _sync_metadata(
                        api=api,
                        store=store,
                        mode=args.mode,
                        selected_albums=args.album,
                        limit=args.limit,
                        logger=logger,
                    )
                else:
                    logger.info("已启用 --skip-sync，跳过云端元数据拉取，直接使用本地状态库。")
            except KeyboardInterrupt:
                logger.warning("元数据同步阶段被用户中断 (Ctrl+C)，正在生成结果总结...")
                summary = RunSummary(
                    mode=args.mode,
                    output_dir=output_dir,
                    total=0,
                    downloaded=0,
                    skipped=0,
                    failed=0,
                    interrupted=True,
                )
                written_path = write_summary_file(summary, summary_path)
                logger.info("\n%s", format_summary(summary).rstrip())
                logger.info("结果总结已写入: %s", written_path)
                return 130

            with DownloadEngine(
                store=store,
                api=api,
                output_dir=output_dir,
                workers=args.workers,
                max_retries=args.retries,
                show_progress=not args.no_progress,
                logger=logger,
            ) as engine:
                summary = engine.run(
                    mode=args.mode,
                    album_titles=args.album,
                    retry_failed_only=args.retry_failed,
                    limit=args.limit,
                )

            written_path = write_summary_file(summary, summary_path)
            logger.info("\n%s", format_summary(summary).rstrip())
            logger.info("结果总结已写入: %s", written_path)

            if summary.interrupted:
                return 130
            return 0 if summary.failed == 0 else 1

    except KeyboardInterrupt:
        summary = RunSummary(
            mode=args.mode,
            output_dir=output_dir,
            total=0,
            downloaded=0,
            skipped=0,
            failed=0,
            interrupted=True,
        )
        written_path = write_summary_file(summary, summary_path)
        logger.warning("任务已中断，结果总结已写入: %s", written_path)
        return 130
    except AuthError as exc:
        logger.error("%s", exc)
        return 2
    except ApiError as exc:
        logger.error("接口请求异常: %s", exc)
        return 1
    except Exception as exc:
        logger.exception("运行过程中出现未预期错误: %s", exc)
        return 1
    finally:
        for h in list(logger.handlers):
            logger.removeHandler(h)
            h.close()


if __name__ == "__main__":
    sys.exit(run_cli())
