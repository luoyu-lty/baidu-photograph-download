from __future__ import annotations

from collections.abc import Iterator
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


class ApiError(RuntimeError):
    """Raised when Baidu Yike API returns a non-zero errno or invalid payload."""

    def __init__(self, message: str, errno: int | None = None) -> None:
        super().__init__(message)
        self.errno = errno


class AuthError(ApiError):
    """Raised when Cookie or bdstoken is invalid/expired (errno == -6)."""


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
    ) -> None:
        self.config = config
        self.base_url = base_url.rstrip("/")
        self.api_host = (urlparse(self.base_url).hostname or "").lower()
        self.timeout = timeout
        self.session = BaiduSafeSession()

        pool_sz = max(16, int(pool_maxsize))
        retry_strategy = Retry(
            total=3,
            backoff_factor=0.5,
            status_forcelist=[429, 500, 502, 503, 504],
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

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> YikeApiClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def get_download_headers(self) -> dict[str, str]:
        return dict(self.headers)

    def _request_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            resp = self.session.get(url, params=params, headers=self.headers, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as exc:
            raise ApiError(f"请求接口失败 ({path}): {exc}") from exc
        except ValueError as exc:
            raise ApiError(f"接口返回非 JSON 数据 ({path}): {exc}") from exc

        if not isinstance(data, dict):
            raise ApiError(f"接口响应格式异常 ({path}): {data!r}")

        try:
            errno = int(data.get("errno") or 0)
        except (TypeError, ValueError):
            errno = -1

        if errno == -6:
            raise AuthError(
                "一刻相册认证失败 (errno=-6)：Cookie 或 bdstoken 已过期，请重新从浏览器复制并更新 settings.local.json。",
                errno=-6,
            )
        if errno != 0:
            raise ApiError(f"一刻相册接口返回错误 ({path}, errno={errno}): {data}", errno=errno)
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

    def get_download_link(self, fsid: int) -> str:
        data = self._request_json(
            "/youai/file/v2/download",
            {
                "clienttype": self.config.clienttype,
                "bdstoken": self.config.bdstoken,
                "fsid": int(fsid),
            },
        )
        dlink = str(data.get("dlink") or "").strip()
        if not dlink:
            raise ApiError(f"未获取到有效下载直链 (fsid={fsid}): {data}")
        return dlink
