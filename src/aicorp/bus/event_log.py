"""Append-only event log on SQLite. S1 Data implements bus.contracts.EventLog."""

from __future__ import annotations


class SqliteEventLog:
    """Implements aicorp.bus.contracts.EventLog."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        raise NotImplementedError("S1 Data")
