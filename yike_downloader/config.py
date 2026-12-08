from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re


class ConfigError(ValueError):
    """Raised when configuration file is missing, malformed, or unconfigured."""


PLACEHOLDER_VALUES = {
    "一串长数据",
    "一串很长很长的数据",
    "你的bdstoken",
    "你的cookie",
    "填入你复制的bdstoken",
    "填入你复制的完整cookie",
    "your_bdstoken",
    "your_cookie",
}

_COOKIE_PREFIX_RE = re.compile(r"^cookie\s*:\s*", re.IGNORECASE)


@dataclass(frozen=True)
class AppConfig:
    clienttype: int
    bdstoken: str
    cookie: str
    need_thumbnail: int
    need_filter_hidden: int
    source_path: Path


def _is_placeholder(value: str) -> bool:
    normalized = value.strip()
    if not normalized:
        return True
    return normalized.lower() in PLACEHOLDER_VALUES or normalized in PLACEHOLDER_VALUES


def _clean_cookie(raw_cookie: str) -> str:
    # Collapse accidental CR/LF line breaks from browser copy-paste and strip leading "Cookie:"
    cleaned = " ".join(part.strip() for part in raw_cookie.splitlines() if part.strip())
    cleaned = _COOKIE_PREFIX_RE.sub("", cleaned).strip()
    return cleaned


def resolve_config_path(explicit_path: Path | None = None, base_dir: Path | None = None) -> Path:
    if explicit_path is not None:
        if not explicit_path.exists():
            raise ConfigError(f"指定的配置文件不存在: {explicit_path}")
        return explicit_path

    root = base_dir if base_dir is not None else Path.cwd()
    local_cfg = root / "settings.local.json"
    if local_cfg.exists():
        return local_cfg

    default_cfg = root / "settings.json"
    if default_cfg.exists():
        return default_cfg

    raise ConfigError(
        f"未找到配置文件: 请在 {root} 下创建 settings.local.json（推荐）或 settings.json"
    )


def load_config(explicit_path: Path | None = None, base_dir: Path | None = None) -> AppConfig:
    cfg_path = resolve_config_path(explicit_path=explicit_path, base_dir=base_dir)
    try:
        raw_text = cfg_path.read_text(encoding="utf-8-sig")
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"配置文件 JSON 格式错误 ({cfg_path}): {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件 ({cfg_path}): {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigError(f"配置文件顶层必须是 JSON 对象 ({cfg_path})")

    bdstoken = "".join(str(data.get("bdstoken") or "").split())
    raw_cookie = str(data.get("Cookie") if "Cookie" in data else (data.get("cookie") or ""))
    cookie = _clean_cookie(raw_cookie)

    if _is_placeholder(bdstoken):
        raise ConfigError(
            f"配置文件 ({cfg_path}) 中的 bdstoken 未填写或仍为模板占位符；"
            "建议复制 settings.json 为 settings.local.json 后填入真实的 bdstoken 与 Cookie。"
        )
    if _is_placeholder(cookie):
        raise ConfigError(
            f"配置文件 ({cfg_path}) 中的 Cookie 未填写或仍为模板占位符；"
            "建议复制 settings.json 为 settings.local.json 后填入真实的 bdstoken 与 Cookie。"
        )

    try:
        bdstoken.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ConfigError(f"配置文件 ({cfg_path}) 中的 bdstoken 含有非法非 ASCII 字符") from exc

    try:
        cookie.encode("latin-1")
    except UnicodeEncodeError as exc:
        raise ConfigError(
            f"配置文件 ({cfg_path}) 中的 Cookie 含有非法非 Latin-1 字符（如中文占位符），请重新复制真实请求头 Cookie"
        ) from exc

    try:
        clienttype = int(data.get("clienttype", 70))
        need_thumbnail = int(data.get("need_thumbnail", 1))
        need_filter_hidden = int(data.get("need_filter_hidden", 0))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"配置文件数值字段格式错误 ({cfg_path}): {exc}") from exc

    return AppConfig(
        clienttype=clienttype,
        bdstoken=bdstoken,
        cookie=cookie,
        need_thumbnail=need_thumbnail,
        need_filter_hidden=need_filter_hidden,
        source_path=cfg_path,
    )
