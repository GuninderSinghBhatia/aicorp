"""SQLite implementation of bus.contracts.Store. S1 Data implements. Part C 2.3."""

from __future__ import annotations

from pathlib import Path


class SqliteStore:
    """Implements aicorp.bus.contracts.Store. Applies bus/schema.sql on open.

    `self.events` is a SqliteEventLog (bus/event_log.py) sharing this connection and lock.
    """

    def __init__(self, path: Path | str) -> None:
        raise NotImplementedError("S1 Data")
