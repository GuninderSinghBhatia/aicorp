"""Shared SQLite connection, lock and transaction helper for SqliteStore and SqliteEventLog.

One connection per process (check_same_thread=False) guarded by a reentrant lock, because
agent turns run in parallel threads. The connection runs in autocommit mode
(isolation_level=None): reads outside a transaction always see the latest committed state,
including writes from other processes (`aicorp kill`). Writes use BEGIN IMMEDIATE so a
writer takes the DB write lock up front instead of failing on a read-to-write upgrade.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic_core import to_jsonable_python

BUSY_TIMEOUT_S = 30.0


def schema_sql() -> str:
    return (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")


def to_iso(dt: datetime | None) -> str | None:
    """ISO-8601 UTC with fixed microsecond precision (sorts lexicographically)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def now_iso() -> str:
    return to_iso(datetime.now(UTC))  # type: ignore[return-value]


def to_json(value: Any) -> str:
    return json.dumps(to_jsonable_python(value))


class SqliteDb:
    """Connection + RLock + nested-safe transactions."""

    def __init__(self, path: Path | str, *, timeout: float = BUSY_TIMEOUT_S) -> None:
        self.path = str(path)
        self.lock = threading.RLock()
        self._depth = 0  # transaction nesting depth; only touched while holding self.lock
        self.conn = sqlite3.connect(
            self.path, timeout=timeout, check_same_thread=False, isolation_level=None
        )
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.executescript(schema_sql())
            # executescript applies PRAGMA foreign_keys; set again in case of an empty script.
            self.conn.execute("PRAGMA foreign_keys = ON")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Write transaction. Nested calls in the same thread join the outer transaction."""
        with self.lock:
            if self._depth > 0:
                self._depth += 1
                try:
                    yield self.conn
                finally:
                    self._depth -= 1
                return
            self.conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise
            finally:
                self._depth = 0

    def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self.lock:
            row: sqlite3.Row | None = self.conn.execute(sql, params).fetchone()
            return row

    def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self.lock:
            return list(self.conn.execute(sql, params).fetchall())

    def close(self) -> None:
        with self.lock:
            self.conn.close()
