"""SQLite-backed work queue + result store.

Every discovered URL is a row. `status` drives the lifecycle:

    pending -> ok | skipped | failed | error(retryable, attempts++)

Because discovery and fetching are decoupled through this table, a run can be
interrupted at any point and resumed without losing or repeating work.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterator, Optional

from .models import Item, utcnow_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    url           TEXT PRIMARY KEY,
    source        TEXT,
    status        TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    error         TEXT,
    discovered_at TEXT,
    fetched_at    TEXT,
    meta          TEXT,
    data          TEXT
);
CREATE INDEX IF NOT EXISTS idx_records_status ON records(status);
CREATE TABLE IF NOT EXISTS http_cache (
    url           TEXT PRIMARY KEY,
    etag          TEXT,
    last_modified TEXT,
    updated_at    TEXT
);
"""


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


class Store:
    def __init__(self, path: str | Path = "scrapeline.db"):
        if str(path) != ":memory:":
            Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # -- writes ----------------------------------------------------------------
    def add_pending(self, item: Item, *, requeue: bool = False) -> bool:
        """Insert a discovered URL. Returns True if it was new."""
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO records(url, source, status, discovered_at, meta) "
                "VALUES(?, ?, 'pending', ?, ?) ON CONFLICT(url) DO NOTHING",
                (item.url, item.source, utcnow_iso(), _dumps(item.meta)),
            )
            if cur.rowcount:
                return True
            if requeue:
                self.conn.execute(
                    "UPDATE records SET status='pending', attempts=0, meta=? WHERE url=?",
                    (_dumps(item.meta), item.url),
                )
            return False

    def mark_ok(self, url: str, data: dict) -> None:
        self._update(url, "ok", data=_dumps(data), error=None, reset=True)

    def mark_skipped(self, url: str, reason: str) -> None:
        self._update(url, "skipped", error=reason, reset=True)

    def mark_failed(self, url: str, error: str) -> None:
        self._update(url, "failed", error=error)

    def mark_error(self, url: str, error: str) -> None:
        self._update(url, "error", error=error, bump=True)

    def _update(self, url, status, *, data=None, error=None, reset=False, bump=False):
        with self._lock:
            self.conn.execute(
                "UPDATE records SET status=?, error=?, fetched_at=?, "
                "data=COALESCE(?, data), "
                "attempts = CASE WHEN ? THEN 0 WHEN ? THEN attempts + 1 ELSE attempts END "
                "WHERE url=?",
                (status, error, utcnow_iso(), data, int(reset), int(bump), url),
            )

    def requeue(self, statuses: tuple[str, ...]) -> int:
        marks = ",".join("?" * len(statuses))
        with self._lock:
            cur = self.conn.execute(
                f"UPDATE records SET status='pending', attempts=0 WHERE status IN ({marks})", statuses)
            self.conn.commit()
            return cur.rowcount

    def requeue_older_than(self, iso_cutoff: str) -> int:
        with self._lock:
            cur = self.conn.execute(
                "UPDATE records SET status='pending', attempts=0 "
                "WHERE status='ok' AND fetched_at < ?", (iso_cutoff,))
            self.conn.commit()
            return cur.rowcount

    def commit(self) -> None:
        with self._lock:
            self.conn.commit()

    # -- reads -----------------------------------------------------------------
    def queue(self, max_attempts: int, limit: Optional[int] = None) -> list[Item]:
        sql = ("SELECT url, source, meta FROM records "
               "WHERE status='pending' OR (status='error' AND attempts < ?) "
               "ORDER BY discovered_at, rowid")
        args: list[Any] = [max_attempts]
        if limit:
            sql += " LIMIT ?"
            args.append(limit)
        with self._lock:
            rows = self.conn.execute(sql, args).fetchall()
        return [Item(r["url"], r["source"] or "", json.loads(r["meta"] or "{}")) for r in rows]

    def iter_records(self, status: str = "ok", source: Optional[str] = None) -> Iterator[dict]:
        sql = "SELECT url, source, fetched_at, data FROM records WHERE status=?"
        args: list[Any] = [status]
        if source:
            sql += " AND source=?"
            args.append(source)
        sql += " ORDER BY rowid"
        with self._lock:
            rows = self.conn.execute(sql, args).fetchall()
        for r in rows:
            row = {"url": r["url"], "source": r["source"], "fetched_at": r["fetched_at"]}
            row.update(json.loads(r["data"] or "{}"))
            yield row

    def stats(self) -> dict[str, int]:
        with self._lock:
            rows = self.conn.execute("SELECT status, COUNT(*) n FROM records GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    def recent_errors(self, limit: int = 10) -> list[tuple[str, str, str]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT status, url, error FROM records WHERE status IN ('failed','error') "
                "ORDER BY fetched_at DESC LIMIT ?", (limit,)).fetchall()
        return [(r["status"], r["url"], r["error"]) for r in rows]

    # -- HTTP validators (ETag / Last-Modified) ----------------------------------
    def get_validators(self, url: str) -> tuple[Optional[str], Optional[str]]:
        with self._lock:
            r = self.conn.execute(
                "SELECT etag, last_modified FROM http_cache WHERE url=?", (url,)).fetchone()
        return (r["etag"], r["last_modified"]) if r else (None, None)

    def set_validators(self, url: str, etag: Optional[str], last_modified: Optional[str]) -> None:
        if not (etag or last_modified):
            return
        with self._lock:
            self.conn.execute(
                "INSERT INTO http_cache(url, etag, last_modified, updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(url) DO UPDATE SET etag=excluded.etag, "
                "last_modified=excluded.last_modified, updated_at=excluded.updated_at",
                (url, etag, last_modified, utcnow_iso()))
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.commit()
            self.conn.close()
