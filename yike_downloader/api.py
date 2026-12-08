from __future__ import annotations

from collections.abc import Iterator
import threading
import time
from typing import Any
from urllib.parse import urlparse
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from yike_downloader.config import AppConfig

DEFAULT_BASE_URL = "https://photo.baidu.com"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
RATE_LIMIT_ERRNOS = frozenset({429, 50000, 50005})


class ApiError(RuntimeError):
    """Raised when Baidu Yike API returns a non-zero errno or invalid payload."""

    def __init__(self, message: str, errno: int | None = None, http_status: int | None = None) -> None:
        super().__init__(message)
        self.errno = errno
        self.http_status = http_status


class AuthError(ApiError):
    """Raised when Cookie or bdstoken is invalid/expired (errno == -6)."""


class RateLimitError(ApiError):
    """Raised when Baidu Yike API throttles requests (errno 50000 / 50005 or HTTP 429)."""


def is_baidu_cookie_host(hostname: str | None, allowed_custom_host: str | None = None) -> bool:
    if not hostname:
        return False
    host = hostname.lower()
    if allowed_custom_host and host == allowed_custom_host.lower():
        return True
    return host == "baidu.com" or host.endswith(".baidu.com")


class BaiduSafeSession(requests.Session):
    """Strips raw Cookie headers when HTTP 302 redirects cross off *.baidu.com to CDN hosts."""

    def rebuild_auth(
        self,
        prepared_request: requests.PreparedRequest,
        response: requests.Response,
    ) -> None:
        super().rebuild_auth(prepared_request, response)
        orig_host = (urlparse(response.request.url or "").hostname or "").lower()
        new_host = (urlparse(prepared_request.url or "").hostname or "").lower()
        if new_host and new_host != orig_host and not is_baidu_cookie_host(new_host):
            prepared_request.headers.pop("Cookie", None)


class YikeApiClient:
    def __init__(
        self,
        config: AppConfig,
        base_url: str = DEFAULT_BASE_URL,
        pool_maxsize: int = 32,
        timeout: float = 30.0,
        dlink_interval: float = 0.0,
        channel_cooldown_sec: float = 120.0,
    ) -> None:
        self.config = config
        self.base_url = base_url.rstrip("/")
        self.api_host = (urlparse(self.base_url).hostname or "").lower()
        self.timeout = timeout
        self.dlink_interval = max(0.0, float(dlink_interval))
        self.channel_cooldown_sec = max(0.0, float(channel_cooldown_sec))
        self.session = BaiduSafeSession()

        pool_sz = max(16, int(pool_maxsize))
        retry_strategy = Retry(
            total=3,
            backoff_factor=0.5,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=["GET", "HEAD"],
        )
        adapter = HTTPAdapter(
            pool_connections=pool_sz,
            pool_maxsize=pool_sz,
            max_retries=retry_strategy,
        )
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

        self.headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": "https://photo.baidu.com/",
            "Cookie": self.config.cookie,
        }

        # Build multi-channel direct-link failover chain:
        # v2(cfg_ct) -> v2(0) -> v1(cfg_ct) -> v1(0)
        cts: list[int] = [int(self.config.clienttype)]
        if 0 not in cts:
            cts.append(0)
        self._dlink_channels: list[tuple[str, str, int]] = [
            *( (f"v2_{ct}", "v2", ct) for ct in cts ),
            *( (f"v1_{ct}", "v1", ct) for ct in cts ),
        ]
        self._cooldown_lock = threading.Lock()
        self._channel_cooldown_until: dict[str, float] = {}

        self._pace_lock = threading.Lock()
        self._next_dlink_ts: float = 0.0

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> YikeApiClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def get_download_headers(self) -> dict[str, str]:
        return dict(self.headers)

    def _pace_dlink_request(self) -> None:
        if self.dlink_interval <= 0:
            return
        with self._pace_lock:
            now = time.monotonic()
            wait_sec = max(0.0, self._next_dlink_ts - now)
            self._next_dlink_ts = max(now, self._next_dlink_ts) + self.dlink_interval
        if wait_sec > 0:
            time.sleep(wait_sec)

    def _raise_for_errno(self, path: str, data: dict[str, Any]) -> None:
        try:
            errno = int(data.get("errno") or 0)
        except (TypeError, ValueError):
            errno = -1

        if errno == 0:
            return
        if errno == -6:
            raise AuthError(
                "一刻相册认证失败 (errno=-6)：Cookie 或 bdstoken 已过期，请重新从浏览器复制并更新 settings.local.json。",
                errno=-6,
            )
        if errno in RATE_LIMIT_ERRNOS:
            raise RateLimitError(
                f"一刻相册接口触发频控 ({path}, errno={errno}): {data}",
                errno=errno,
            )
        raise ApiError(f"一刻相册接口返回错误 ({path}, errno={errno}): {data}", errno=errno)

    def _request_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            resp = self.session.get(url, params=params, headers=self.headers, timeout=self.timeout)
            if resp.status_code == 429:
                raise RateLimitError(f"请求过于频繁 ({path}, HTTP 429)", errno=429, http_status=429)
            resp.raise_for_status()
            data = resp.json()
        except RateLimitError:
            raise
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            raise ApiError(f"请求接口失败 ({path}): {exc}", http_status=status) from exc
        except requests.RequestException as exc:
            raise ApiError(f"请求接口失败 ({path}): {exc}") from exc
        except ValueError as exc:
            raise ApiError(f"接口返回非 JSON 数据 ({path}): {exc}") from exc

        if not isinstance(data, dict):
            raise ApiError(f"接口响应格式异常 ({path}): {data!r}")

        self._raise_for_errno(path, data)
        return data

    def verify_auth(self) -> None:
        self._request_json(
            "/youai/file/v1/list",
            {
                "clienttype": self.config.clienttype,
                "bdstoken": self.config.bdstoken,
                "limit": 1,
                "need_thumbnail": 0,
                "need_filter_hidden": self.config.need_filter_hidden,
            },
        )

    def iter_timeline_files(self, limit: int = 100) -> Iterator[list[dict[str, Any]]]:
        cursor: str | None = None
        seen_cursors: set[str] = set()

        while True:
            params: dict[str, Any] = {
                "clienttype": self.config.clienttype,
                "bdstoken": self.config.bdstoken,
                "limit": limit,
                "need_thumbnail": self.config.need_thumbnail,
                "need_filter_hidden": self.config.need_filter_hidden,
            }
            if cursor:
                params["cursor"] = cursor

            data = self._request_json("/youai/file/v1/list", params)
            items = data.get("list") or []
            if not items:
                break
            yield items

            has_more = int(data.get("has_more") or 0)
            next_cursor = str(data.get("cursor") or "").strip()
            if not has_more or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    def iter_albums(self, limit: int = 30) -> Iterator[dict[str, Any]]:
        cursor: str | None = None
        seen_cursors: set[str] = set()

        while True:
            params: dict[str, Any] = {
                "clienttype": self.config.clienttype,
                "bdstoken": self.config.bdstoken,
                "limit": limit,
            }
            if cursor:
                params["cursor"] = cursor

            data = self._request_json("/youai/album/v1/list", params)
            albums = data.get("list") or []
            if not albums:
                break
            for album in albums:
                yield album

            has_more = int(data.get("has_more") or 0)
            next_cursor = str(data.get("cursor") or "").strip()
            if not has_more or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    def iter_album_files(self, album_id: str, tid: str = "", limit: int = 100) -> Iterator[list[dict[str, Any]]]:
        cursor: str | None = None
        seen_cursors: set[str] = set()

        while True:
            params: dict[str, Any] = {
                "clienttype": self.config.clienttype,
                "bdstoken": self.config.bdstoken,
                "album_id": album_id,
                "tid": tid,
                "limit": limit,
                "need_amount": 1,
            }
            if cursor:
                params["cursor"] = cursor

            data = self._request_json("/youai/album/v1/listfile", params)
            items = data.get("list") or []
            if not items:
                break
            yield items

            has_more = int(data.get("has_more") or 0)
            next_cursor = str(data.get("cursor") or "").strip()
            if not has_more or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    def _fetch_dlink_v2(self, clienttype: int, fsid: int) -> str:
        data = self._request_json(
            "/youai/file/v2/download",
            {
                "clienttype": clienttype,
                "bdstoken": self.config.bdstoken,
                "fsid": int(fsid),
            },
        )
        dlink = str(data.get("dlink") or "").strip()
        if not dlink:
            raise ApiError(f"未获取到有效下载直链 (fsid={fsid}): {data}")
        return dlink

    def _fetch_dlink_v1(self, clienttype: int, fsid: int) -> str:
        path = "/youai/file/v1/download"
        url = f"{self.base_url}{path}"
        params = {
            "clienttype": clienttype,
            "bdstoken": self.config.bdstoken,
            "fsid": int(fsid),
        }
        try:
            resp = self.session.get(
                url,
                params=params,
                headers=self.headers,
                allow_redirects=False,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise ApiError(f"请求接口失败 ({path}): {exc}") from exc

        if resp.status_code == 429:
            raise RateLimitError(f"请求过于频繁 ({path}, HTTP 429)", errno=429, http_status=429)
        if resp.status_code in (301, 302, 303, 307, 308):
            loc = str(resp.headers.get("Location") or "").strip()
            if loc:
                return loc
            raise ApiError(f"接口 302 响应缺少 Location 头 ({path}, fsid={fsid})")

        ctype = (resp.headers.get("Content-Type") or "").lower()
        body_text = resp.text[:2048].strip()
        if "json" in ctype or body_text.startswith("{"):
            try:
                data = resp.json()
            except ValueError:
                data = None
            if isinstance(data, dict):
                self._raise_for_errno(path, data)
                dlink = str(data.get("dlink") or "").strip()
                if dlink:
                    return dlink

        raise ApiError(
            f"未获取到有效 v1 下载重定向 ({path}, HTTP {resp.status_code})",
            http_status=resp.status_code,
        )

    def reset_channel_cooldowns(self) -> None:
        with self._cooldown_lock:
            self._channel_cooldown_until.clear()

    def _candidate_channels(self) -> list[tuple[str, str, int]]:
        now = time.monotonic()
        with self._cooldown_lock:
            healthy = [
                ch
                for ch in self._dlink_channels
                if self._channel_cooldown_until.get(ch[0], 0.0) <= now
            ]
            if healthy:
                return healthy
            # All channels cooling down: probe the one closest to expiry first
            return sorted(
                self._dlink_channels,
                key=lambda ch: self._channel_cooldown_until.get(ch[0], 0.0),
            )[:1]

    def _mark_channel_cooldown(self, ch_id: str) -> None:
        if self.channel_cooldown_sec <= 0:
            return
        with self._cooldown_lock:
            self._channel_cooldown_until[ch_id] = time.monotonic() + self.channel_cooldown_sec

    def _clear_channel_cooldown(self, ch_id: str) -> None:
        with self._cooldown_lock:
            self._channel_cooldown_until.pop(ch_id, None)

    def get_download_link(self, fsid: int) -> str:
        candidates = self._candidate_channels()
        last_rate_err: RateLimitError | None = None
        last_api_err: ApiError | None = None

        for ch_id, version, ct in candidates:
            self._pace_dlink_request()
            try:
                if version == "v2":
                    dlink = self._fetch_dlink_v2(ct, fsid)
                else:
                    dlink = self._fetch_dlink_v1(ct, fsid)
                self._clear_channel_cooldown(ch_id)
                return dlink
            except AuthError:
                raise
            except RateLimitError as exc:
                self._mark_channel_cooldown(ch_id)
                last_rate_err = exc
                continue
            except ApiError as exc:
                # If v1 endpoint is unmounted (404) in a test stub, continue;
                # otherwise (e.g. errno=2 unowned/invalid fsid), fail fast without hammering other channels.
                last_api_err = exc
                if exc.http_status == 404:
                    continue
                raise

        if last_rate_err is not None:
            raise last_rate_err
        if last_api_err is not None:
            raise last_api_err
        raise ApiError(f"未获取到有效下载直链 (fsid={fsid})")
