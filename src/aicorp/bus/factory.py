"""Which store backs a run (V5). FROZEN (Phase 0).

settings.database_url None -> SqliteStore(settings.db_path) (default, dev and tests);
"postgresql://..." / "postgres://..." -> PostgresStore (bus/store_pg.py, stream S1).
Every component that opens a store goes through open_store, never SqliteStore directly.
"""

from __future__ import annotations

from aicorp.bus.contracts import Store
from aicorp.config import Settings

PG_SCHEMES = ("postgresql://", "postgres://")


def is_postgres(settings: Settings) -> bool:
    return bool(settings.database_url) and settings.database_url.startswith(PG_SCHEMES)  # type: ignore[union-attr]


def open_store(settings: Settings) -> Store:
    if is_postgres(settings):
        from aicorp.bus.store_pg import PostgresStore

        return PostgresStore(settings.database_url)  # type: ignore[arg-type]
    if settings.database_url:
        raise ValueError("AICORP_DATABASE_URL must start with postgresql:// (or be unset)")
    from aicorp.bus.store import SqliteStore

    settings.ensure_dirs()
    return SqliteStore(settings.db_path)
