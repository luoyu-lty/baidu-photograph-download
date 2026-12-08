from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Mapping

from yike_downloader.linker import extract_capture_time, extract_remote_filename


@dataclass
class WorkItem:
    fsid: int
    filename: str
    remote_path: str
    md5: str
    size: int
    category: int
    capture_date: str
    capture_ts: int | None
    in_timeline: bool
    cached_dlink: str | None
    status: str
    primary_local_path: str | None
    last_error: str | None
    album_folders: list[str]
    album_titles: list[str]


def _is_valid_file_item(item: Mapping[str, Any]) -> bool:
    raw_fsid = item.get("fsid")
    if raw_fsid is None or raw_fsid == "":
        return False
    try:
        int(raw_fsid)
    except (TypeError, ValueError):
        return False
    if int(item.get("isdir") or 0) != 0:
        return False
    return True


class StateStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=30.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode = WAL;
                PRAGMA synchronous = NORMAL;
                PRAGMA foreign_keys = ON;

                CREATE TABLE IF NOT EXISTS files (
                    fsid INTEGER PRIMARY KEY,
                    filename TEXT NOT NULL,
                    remote_path TEXT NOT NULL,
                    md5 TEXT NOT NULL DEFAULT '',
                    size INTEGER NOT NULL DEFAULT 0,
                    category INTEGER NOT NULL DEFAULT 0,
                    capture_date TEXT NOT NULL,
                    capture_ts INTEGER,
                    in_timeline INTEGER NOT NULL DEFAULT 0,
                    cached_dlink TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    primary_local_path TEXT,
                    last_error TEXT,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS albums (
                    album_id TEXT PRIMARY KEY,
                    tid TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    folder_name TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS album_files (
                    album_id TEXT NOT NULL,
                    fsid INTEGER NOT NULL,
                    PRIMARY KEY (album_id, fsid),
                    FOREIGN KEY (album_id) REFERENCES albums(album_id) ON DELETE CASCADE,
                    FOREIGN KEY (fsid) REFERENCES files(fsid) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
                CREATE INDEX IF NOT EXISTS idx_album_files_fsid ON album_files(fsid);
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _normalize_file_record(self, item: Mapping[str, Any], in_timeline: int) -> tuple[Any, ...]:
        fsid = int(item["fsid"])
        raw_path = str(
            item.get("path") or item.get("server_filename") or item.get("filename") or ""
        ).strip()
        if raw_path:
            remote_path = raw_path
            filename = extract_remote_filename(raw_path, fsid)
        else:
            remote_path = f"/youa/unknown/{fsid}"
            filename = f"file_{fsid}"

        md5 = str(item.get("md5") or "").strip().lower()
        size = int(item.get("size") or 0)
        category = int(item.get("category") or 0)
        capture_date, capture_ts = extract_capture_time(item)
        dlink_raw = str(item.get("dlink") or "").strip()
        cached_dlink = dlink_raw if dlink_raw else None
        now = time.time()
        return (
            fsid,
            filename,
            remote_path,
            md5,
            size,
            category,
            capture_date,
            capture_ts,
            in_timeline,
            cached_dlink,
            now,
        )

    def upsert_timeline_files(self, items: list[Mapping[str, Any]]) -> int:
        valid = [it for it in items if _is_valid_file_item(it)]
        if not valid:
            return 0
        rows = [self._normalize_file_record(it, in_timeline=1) for it in valid]
        with self._lock, self._conn:
            self._conn.executemany(
                """
                INSERT INTO files (
                    fsid, filename, remote_path, md5, size, category,
                    capture_date, capture_ts, in_timeline, cached_dlink, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fsid) DO UPDATE SET
                    filename = CASE
                        WHEN excluded.remote_path LIKE '/youa/unknown/%'
                             AND files.remote_path NOT LIKE '/youa/unknown/%'
                        THEN files.filename
                        ELSE excluded.filename
                    END,
                    remote_path = CASE
                        WHEN excluded.remote_path LIKE '/youa/unknown/%'
                             AND files.remote_path NOT LIKE '/youa/unknown/%'
                        THEN files.remote_path
                        ELSE excluded.remote_path
                    END,
                    md5 = CASE WHEN excluded.md5 != '' THEN excluded.md5 ELSE files.md5 END,
                    size = CASE WHEN excluded.size > 0 THEN excluded.size ELSE files.size END,
                    category = CASE WHEN excluded.category > 0 THEN excluded.category ELSE files.category END,
                    capture_date = CASE
                        WHEN files.capture_date = 'unknown-date' THEN excluded.capture_date
                        ELSE files.capture_date
                    END,
                    capture_ts = COALESCE(files.capture_ts, excluded.capture_ts),
                    in_timeline = 1,
                    cached_dlink = COALESCE(excluded.cached_dlink, files.cached_dlink),
                    updated_at = excluded.updated_at
                """,
                rows,
            )
        return len(rows)

    def upsert_album(self, album: Mapping[str, Any], folder_name: str) -> None:
        if album.get("album_id") is None:
            return
        album_id = str(album["album_id"])
        tid = str(album.get("tid") or "")
        title = str(album.get("title") or "").strip() or folder_name
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO albums (album_id, tid, title, folder_name)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(album_id) DO UPDATE SET
                    tid = excluded.tid,
                    title = excluded.title,
                    folder_name = excluded.folder_name
                """,
                (album_id, tid, title, folder_name),
            )

    def get_all_albums(self) -> list[dict[str, str]]:
        with self._lock:
            cur = self._conn.execute("SELECT album_id, tid, title, folder_name FROM albums ORDER BY rowid")
            return [dict(r) for r in cur.fetchall()]

    def upsert_album_files(self, album_id: str, items: list[Mapping[str, Any]]) -> int:
        valid_items = [it for it in items if _is_valid_file_item(it)]
        if not valid_items:
            return 0
        file_rows = [self._normalize_file_record(it, in_timeline=0) for it in valid_items]
        rel_rows = [(str(album_id), int(it["fsid"])) for it in valid_items]
        with self._lock, self._conn:
            self._conn.executemany(
                """
                INSERT INTO files (
                    fsid, filename, remote_path, md5, size, category,
                    capture_date, capture_ts, in_timeline, cached_dlink, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fsid) DO UPDATE SET
                    filename = CASE
                        WHEN files.remote_path NOT LIKE '/youa/unknown/%' AND files.filename != ''
                        THEN files.filename
                        ELSE excluded.filename
                    END,
                    remote_path = CASE
                        WHEN files.remote_path NOT LIKE '/youa/unknown/%' AND files.remote_path != ''
                        THEN files.remote_path
                        ELSE excluded.remote_path
                    END,
                    md5 = CASE WHEN excluded.md5 != '' THEN excluded.md5 ELSE files.md5 END,
                    size = CASE WHEN excluded.size > 0 THEN excluded.size ELSE files.size END,
                    category = CASE WHEN excluded.category > 0 THEN excluded.category ELSE files.category END,
                    capture_date = CASE
                        WHEN files.capture_date = 'unknown-date' THEN excluded.capture_date
                        ELSE files.capture_date
                    END,
                    capture_ts = COALESCE(files.capture_ts, excluded.capture_ts),
                    cached_dlink = COALESCE(excluded.cached_dlink, files.cached_dlink),
                    updated_at = excluded.updated_at
                """,
                file_rows,
            )
            self._conn.executemany(
                "INSERT OR IGNORE INTO album_files (album_id, fsid) VALUES (?, ?)",
                rel_rows,
            )
        return len(valid_items)

    def clear_cached_dlink(self, fsid: int) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE files SET cached_dlink = NULL, updated_at = ? WHERE fsid = ?",
                (time.time(), int(fsid)),
            )

    def mark_done(self, fsid: int, primary_local_path: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE files
                SET status = 'done',
                    primary_local_path = ?,
                    last_error = NULL,
                    updated_at = ?
                WHERE fsid = ?
                """,
                (primary_local_path, time.time(), int(fsid)),
            )

    def mark_failed(self, fsid: int, error_msg: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE files
                SET status = 'failed',
                    last_error = ?,
                    updated_at = ?
                WHERE fsid = ?
                """,
                (error_msg, time.time(), int(fsid)),
            )

    def query_work_items(
        self,
        mode: str = "all",
        album_titles: list[str] | None = None,
        retry_failed_only: bool = False,
        limit: int = 0,
    ) -> list[WorkItem]:
        if mode not in ("all", "timeline", "albums"):
            raise ValueError(f"Unsupported mode: {mode}")

        selected_titles = {t.strip() for t in (album_titles or []) if t.strip()}

        # Place dated items ('YYYY-MM-DD') ahead of 'unknown-date' (since ASCII 'u' > '2').
        # When limit > 0 (and not --retry-failed), omit status bucket so repeated `--limit N` runs are idempotent.
        # On full runs (limit == 0), check 'done' items upfront (0.05ms local stat -> instant skip count)
        # followed immediately by healing 'failed' items, then 'pending' items.
        date_order = "CASE WHEN capture_date = 'unknown-date' THEN 1 ELSE 0 END ASC, capture_date DESC, fsid ASC"
        if limit > 0 and not retry_failed_only:
            order_sql = date_order
        else:
            order_sql = (
                "CASE WHEN status = 'done' THEN 0 WHEN status = 'failed' THEN 1 ELSE 2 END, "
                f"{date_order}"
            )

        with self._lock:
            album_cur = self._conn.execute(
                """
                SELECT af.fsid, a.title, a.folder_name
                FROM album_files af
                JOIN albums a ON a.album_id = af.album_id
                ORDER BY a.rowid
                """
            )
            albums_by_fsid: dict[int, list[tuple[str, str]]] = {}
            for r in album_cur.fetchall():
                title = str(r["title"]).strip()
                if selected_titles and title not in selected_titles:
                    continue
                albums_by_fsid.setdefault(int(r["fsid"]), []).append((title, str(r["folder_name"])))

            where_clauses: list[str] = []
            params: list[Any] = []
            if retry_failed_only:
                where_clauses.append("status = 'failed'")
            if mode == "timeline":
                where_clauses.append("in_timeline = 1")

            where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
            file_cur = self._conn.execute(
                f"""
                SELECT fsid, filename, remote_path, md5, size, category,
                       capture_date, capture_ts, in_timeline, cached_dlink,
                       status, primary_local_path, last_error
                FROM files
                {where_sql}
                ORDER BY {order_sql}
                """,
                params,
            )

            results: list[WorkItem] = []
            for row in file_cur.fetchall():
                fsid = int(row["fsid"])
                in_tl = bool(row["in_timeline"])
                matched_albums = albums_by_fsid.get(fsid, [])

                if mode == "albums" and not matched_albums:
                    continue
                if mode == "all":
                    if selected_titles:
                        if not matched_albums:
                            continue
                        in_tl = False
                    elif not in_tl and not matched_albums:
                        continue

                titles = [t for t, _ in matched_albums]
                folders = [f for _, f in matched_albums]

                results.append(
                    WorkItem(
                        fsid=fsid,
                        filename=str(row["filename"]),
                        remote_path=str(row["remote_path"]),
                        md5=str(row["md5"] or ""),
                        size=int(row["size"] or 0),
                        category=int(row["category"] or 0),
                        capture_date=str(row["capture_date"]),
                        capture_ts=int(row["capture_ts"]) if row["capture_ts"] is not None else None,
                        in_timeline=in_tl if mode != "albums" else False,
                        cached_dlink=str(row["cached_dlink"]) if row["cached_dlink"] else None,
                        status=str(row["status"]),
                        primary_local_path=(
                            str(row["primary_local_path"]) if row["primary_local_path"] else None
                        ),
                        last_error=str(row["last_error"]) if row["last_error"] else None,
                        album_folders=folders,
                        album_titles=titles,
                    )
                )
                if limit > 0 and len(results) >= limit:
                    break

            return results
