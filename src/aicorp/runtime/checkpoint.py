"""The LangGraph checkpointer for a Company (V5). FROZEN (Phase 0).

open_checkpointer(settings) -> (checkpointer, close): SqliteSaver on
settings.checkpoint_path by default; with a Postgres database_url, a PostgresSaver on the
same database (stream S1 implements that branch). close() releases the connection.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

from aicorp.config import Settings


def open_checkpointer(settings: Settings) -> tuple[Any, Callable[[], None]]:
    from aicorp.bus.factory import is_postgres

    if is_postgres(settings):
        return open_postgres_checkpointer(settings.database_url)  # type: ignore[arg-type]
    from langgraph.checkpoint.sqlite import SqliteSaver

    settings.ensure_dirs()
    # Agent turns run on worker threads, so the connection must be shareable;
    # SqliteSaver serialises its own access with a lock.
    conn = sqlite3.connect(str(settings.checkpoint_path), check_same_thread=False)
    return SqliteSaver(conn), conn.close


def open_postgres_checkpointer(url: str) -> tuple[Any, Callable[[], None]]:
    """Stream S1: PostgresSaver (langgraph-checkpoint-postgres) with setup() run once."""
    raise NotImplementedError("the Postgres checkpointer arrives with V5 stream S1")
