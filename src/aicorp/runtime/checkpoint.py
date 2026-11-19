"""The LangGraph checkpointer for a Company (V5). FROZEN (Phase 0).

open_checkpointer(settings) -> (checkpointer, close): SqliteSaver on
settings.checkpoint_path by default; with a Postgres database_url, a PostgresSaver on the
same database (stream S1 implements that branch). close() releases the connection.
"""

from __future__ import annotations

import sqlite3
import threading
import weakref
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
    """Stream S1: PostgresSaver (langgraph-checkpoint-postgres) on a small connection pool,
    with setup() (the saver's own idempotent table migrations) run once per database per
    process. close() closes the pool. The URL is never logged (it may hold a password)."""
    from langgraph.checkpoint.postgres import PostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    # PostgresSaver needs autocommit, dict rows and no server-side prepared statements
    # (the same settings as PostgresSaver.from_conn_string). A pool rather than one
    # connection: the saver serialises its own access, and a pooled connection that died
    # (database restart) is replaced on checkout.
    pool: ConnectionPool[Any] = ConnectionPool(
        url,
        min_size=1,
        max_size=4,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        check=ConnectionPool.check_connection,
        open=True,
        name="aicorp-checkpoint",
    )
    saver = PostgresSaver(pool)
    # Idempotent close, also run at interpreter exit if the caller never closes.
    close = weakref.finalize(saver, pool.close)
    try:
        with _SETUP_LOCK:
            if url not in _SETUP_DONE:
                # A database-wide advisory lock keeps two processes from running the
                # saver's migrations at the same time.
                with pool.connection() as lock_conn:
                    lock_conn.execute("SELECT pg_advisory_lock(%s)", (_SETUP_LOCK_KEY,))
                    try:
                        saver.setup()
                    finally:
                        lock_conn.execute("SELECT pg_advisory_unlock(%s)", (_SETUP_LOCK_KEY,))
                _SETUP_DONE.add(url)
    except BaseException:
        close()
        raise
    return saver, close


# Databases whose checkpoint tables this process already set up (keyed by URL, never logged).
_SETUP_DONE: set[str] = set()
_SETUP_LOCK = threading.Lock()
_SETUP_LOCK_KEY = 0x41_49_43_4F_52_50_43_4B  # "AICORPCK", arbitrary constant
