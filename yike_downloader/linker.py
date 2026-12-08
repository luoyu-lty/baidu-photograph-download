from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import threading
from typing import Any, Mapping

CHINA_TZ = timezone(timedelta(hours=8))

_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_TZ_OFFSET_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})$")
_FRACTIONAL_SEC_RE = re.compile(r"\.\d+")
_TRAILING_TZ_RE = re.compile(r"(Z|[+-]\d{2}:?\d{2})$")

_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

_EXIF_DATE_FORMATS = (
    "%Y:%m:%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y/%m/%d %H:%M:%S",
    "%Y:%m:%d",
    "%Y-%m-%d",
    "%Y/%m/%d",
)

MAX_FOLDER_LEN = 100
MAX_FILE_STEM_LEN = 180
MAX_FILE_EXT_LEN = 20


def _prefix_if_reserved(cleaned: str) -> str:
    # Win32 resolves "CON .jpg" or "NUL.txt" to reserved device names
    stem = cleaned.split(".", 1)[0].rstrip(". ").upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        return f"_{cleaned}"
    return cleaned


def sanitize_folder_name(name: str, fallback: str = "未命名相册") -> str:
    cleaned = _ILLEGAL_CHARS_RE.sub("_", name or "").strip().rstrip(". ")
    if len(cleaned) > MAX_FOLDER_LEN:
        cleaned = cleaned[:MAX_FOLDER_LEN].rstrip(". ")
    if not cleaned:
        return fallback
    return _prefix_if_reserved(cleaned)


def sanitize_filename(name: str, fallback: str = "unnamed") -> str:
    cleaned = _ILLEGAL_CHARS_RE.sub("_", name or "").strip().rstrip(". ")
    if not cleaned:
        return fallback

    p = Path(cleaned)
    stem, suffix = p.stem, p.suffix
    if len(suffix) > MAX_FILE_EXT_LEN:
        stem = cleaned
        suffix = ""
    if len(stem) > MAX_FILE_STEM_LEN:
        stem = stem[:MAX_FILE_STEM_LEN].rstrip(". ") or fallback
    cleaned = f"{stem}{suffix}".rstrip(". ")
    if not cleaned:
        return fallback
    return _prefix_if_reserved(cleaned)


def extract_remote_filename(remote_path: str, fsid: int) -> str:
    base = PurePosixPath((remote_path or "").replace("\\", "/").strip()).name
    return sanitize_filename(base, fallback=f"file_{fsid}")


def _build_tagged_folder(base_folder: str, tag: str) -> str:
    clean_tag = _ILLEGAL_CHARS_RE.sub("_", tag).rstrip(". ")
    max_base = max(1, MAX_FOLDER_LEN - len(clean_tag))
    trimmed = base_folder[:max_base].rstrip(". ") or "album"
    return _prefix_if_reserved(f"{trimmed}{clean_tag}")


def _build_tagged_filename(stem: str, suffix: str, tag: str) -> str:
    clean_tag = _ILLEGAL_CHARS_RE.sub("_", tag).rstrip(". ")
    max_stem = max(1, MAX_FILE_STEM_LEN - len(clean_tag))
    trimmed_stem = stem[:max_stem].rstrip(". ") or "unnamed"
    return _prefix_if_reserved(f"{trimmed_stem}{clean_tag}{suffix}".rstrip(". "))


def _is_valid_disambiguated_folder(prev: str, base_folder: str, album_id: str) -> bool:
    short_id = album_id[-6:]
    if prev in (
        base_folder,
        _build_tagged_folder(base_folder, f"_{short_id}"),
        _build_tagged_folder(base_folder, f"_{album_id}"),
    ):
        return True
    m = re.search(rf"(_{re.escape(short_id)}_\d+)$", prev)
    if m:
        return prev == _build_tagged_folder(base_folder, m.group(1))
    return False


def _parse_tz(tz_str: Any) -> timezone:
    if isinstance(tz_str, str):
        m = _TZ_OFFSET_RE.match(tz_str.strip())
        if m:
            sign = 1 if m.group(1) == "+" else -1
            hours = int(m.group(2))
            minutes = int(m.group(3))
            if hours <= 14 and minutes < 60:
                return timezone(sign * timedelta(hours=hours, minutes=minutes))
    return CHINA_TZ


def _parse_unix_ts(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num <= 0:
        return None
    if num > 1e11:  # milliseconds -> seconds
        num /= 1000.0
    ts = int(num)
    if ts < 0 or ts > 4102444800:  # up to year 2100
        return None
    return ts


def _normalize_dt_string(raw_dt: str, default_tz: timezone) -> tuple[str, timezone]:
    s = raw_dt.strip()
    tz = default_tz
    m_tz = _TRAILING_TZ_RE.search(s)
    if m_tz:
        tok = m_tz.group(1)
        s = s[: m_tz.start()].strip()
        tz = timezone.utc if tok == "Z" else _parse_tz(tok)
    s = _FRACTIONAL_SEC_RE.sub("", s)
    return s, tz


def extract_capture_time(raw_item: Mapping[str, Any]) -> tuple[str, int | None]:
    tz = _parse_tz(raw_item.get("shoot_tz"))

    extra = raw_item.get("extra_info")
    if isinstance(extra, str) and extra.strip().startswith("{"):
        try:
            extra = json.loads(extra)
        except ValueError:
            extra = None

    if isinstance(extra, Mapping):
        dt_raw = str(extra.get("date_time") or "").strip()
        if dt_raw and not dt_raw.startswith("0000"):
            dt_clean, parsed_tz = _normalize_dt_string(dt_raw, tz)
            for fmt in _EXIF_DATE_FORMATS:
                try:
                    parsed = datetime.strptime(dt_clean, fmt).replace(tzinfo=parsed_tz)
                    if 1970 <= parsed.year <= 2100:
                        return parsed.strftime("%Y-%m-%d"), int(parsed.timestamp())
                except ValueError:
                    continue

    for field in ("shoot_time", "ctime", "mtime"):
        ts = _parse_unix_ts(raw_item.get(field))
        if ts is not None:
            dt = datetime.fromtimestamp(ts, tz=tz)
            if 1970 <= dt.year <= 2100:
                return dt.strftime("%Y-%m-%d"), ts

    return "unknown-date", None


def disambiguate_album_folders(
    albums: list[Mapping[str, Any]],
    existing_folders: Mapping[str, str] | None = None,
) -> dict[str, str]:
    result: dict[str, str] = {}
    # Case-insensitive key (.casefold()) so Windows NTFS / macOS APFS never merges distinct albums
    owner_by_folded_folder: dict[str, str] = {}

    # Pass 1: preserve previously persisted folder assignments (if album title was not renamed)
    # so Baidu API mtime-reordering never swaps folders between same-titled albums across runs.
    if existing_folders:
        for album in albums:
            if album.get("album_id") is None:
                continue
            album_id = str(album["album_id"])
            prev = existing_folders.get(album_id)
            if not prev or album_id in result:
                continue
            base_folder = sanitize_folder_name(
                str(album.get("title") or ""),
                fallback=f"album_{album_id[-6:]}",
            )
            if _is_valid_disambiguated_folder(prev, base_folder, album_id):
                folded = prev.casefold()
                if folded not in owner_by_folded_folder:
                    owner_by_folded_folder[folded] = album_id
                    result[album_id] = prev

    # Pass 2: assign folders for newly seen or renamed albums
    for album in albums:
        if album.get("album_id") is None:
            continue
        album_id = str(album["album_id"])
        if album_id in result:
            continue
        base_folder = sanitize_folder_name(str(album.get("title") or ""), fallback=f"album_{album_id[-6:]}")
        candidates = [
            base_folder,
            _build_tagged_folder(base_folder, f"_{album_id[-6:]}"),
            _build_tagged_folder(base_folder, f"_{album_id}"),
        ]
        chosen: str | None = None
        for cand in candidates:
            folded = cand.casefold()
            owner = owner_by_folded_folder.get(folded)
            if owner is None or owner == album_id:
                chosen = cand
                break

        counter = 2
        while chosen is None:
            cand = _build_tagged_folder(base_folder, f"_{album_id[-6:]}_{counter}")
            folded = cand.casefold()
            if folded not in owner_by_folded_folder:
                chosen = cand
                break
            counter += 1

        owner_by_folded_folder[chosen.casefold()] = album_id
        result[album_id] = chosen

    return result


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _slot_key(path: Path) -> Path:
    # Normalize case via casefold() so allocated_slots prevents case-insensitive collisions on all OSes
    return Path(str(path.parent).casefold()) / path.name.casefold()


def _allocate_in_dir(directory: Path, safe_filename: str, fsid: int, allocated_slots: dict[Path, int]) -> Path:
    p = Path(safe_filename)
    stem, suffix = p.stem, p.suffix
    candidates = [
        directory / safe_filename,
        directory / _build_tagged_filename(stem, suffix, f"_{str(fsid)[-6:]}"),
        directory / _build_tagged_filename(stem, suffix, f"_{fsid}"),
    ]

    for cand in candidates:
        key = _slot_key(cand)
        owner = allocated_slots.get(key)
        if owner is None or owner == fsid:
            allocated_slots[key] = fsid
            return cand

    counter = 2
    while True:
        cand = directory / _build_tagged_filename(stem, suffix, f"_{fsid}_{counter}")
        key = _slot_key(cand)
        owner = allocated_slots.get(key)
        if owner is None or owner == fsid:
            allocated_slots[key] = fsid
            return cand
        counter += 1


def plan_file_targets(
    file_row: Any,
    album_folder_names: list[str],
    output_dir: Path,
    mode: str,
    allocated_slots: dict[Path, int],
) -> list[Path]:
    fsid = int(_get_field(file_row, "fsid"))
    raw_filename = str(_get_field(file_row, "filename") or f"file_{fsid}")
    safe_name = sanitize_filename(raw_filename, fallback=f"file_{fsid}")
    capture_date = sanitize_folder_name(
        str(_get_field(file_row, "capture_date") or "unknown-date"),
        fallback="unknown-date",
    )
    in_timeline = bool(_get_field(file_row, "in_timeline", False))

    target_dirs: list[Path] = []
    seen_folded_dirs: set[str] = set()

    if mode in ("all", "timeline") and in_timeline:
        tl_dir = output_dir / "timeline" / capture_date
        target_dirs.append(tl_dir)
        seen_folded_dirs.add(str(tl_dir).casefold())

    if mode in ("all", "albums"):
        for folder in album_folder_names:
            safe_folder = sanitize_folder_name(folder)
            alb_dir = output_dir / "albums" / safe_folder
            folded = str(alb_dir).casefold()
            if folded not in seen_folded_dirs:
                target_dirs.append(alb_dir)
                seen_folded_dirs.add(folded)

    return [_allocate_in_dir(d, safe_name, fsid, allocated_slots) for d in target_dirs]


def apply_mtime(path: Path, capture_ts: int | None) -> None:
    if capture_ts is None or capture_ts <= 0:
        return
    try:
        current_mtime = int(path.stat().st_mtime)
        # Allow <= 2s tolerance for FAT32/exFAT 2-second timestamp resolution
        if abs(current_mtime - capture_ts) <= 2:
            return
    except OSError:
        pass
    try:
        os.utime(path, (capture_ts, capture_ts))
    except OSError:
        pass


def link_or_copy(source: Path, target: Path, capture_ts: int | None = None) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        try:
            if os.path.samefile(source, target):
                apply_mtime(target, capture_ts)
                return "same"
        except OSError:
            pass
        try:
            if target.is_file() and target.stat().st_size == source.stat().st_size:
                apply_mtime(target, capture_ts)
                return "same"
        except OSError:
            pass

    tmp_target = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.linktmp"
    tmp_target.unlink(missing_ok=True)
    action = "linked"
    try:
        try:
            os.link(source, tmp_target)
            action = "linked"
        except OSError:
            shutil.copy2(source, tmp_target)
            action = "copied"

        apply_mtime(tmp_target, capture_ts)
        try:
            os.replace(tmp_target, target)
        except PermissionError:
            if target.exists():
                try:
                    os.chmod(target, 0o666)
                except OSError:
                    pass
            os.replace(tmp_target, target)
        return action
    finally:
        if tmp_target.exists():
            tmp_target.unlink(missing_ok=True)
