"""Versioned SQL migrations for the Postgres store (V5 S1).

Each migration is a file `NNNN_<name>.sql` in this package, applied in version order, once.
Applied versions are recorded in `schema_migrations(version, name, applied_at)`. The whole
run happens in one transaction under a database-wide advisory lock, so two processes
opening the store at the same moment do not apply a migration twice; a failing migration
rolls back completely. Migrations are forward only: never edit an applied file, add a new
higher-numbered one instead.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_FILE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")
# Arbitrary constant key for pg_advisory_xact_lock: "aicorp migrations".
MIGRATION_LOCK_KEY = 0x41_49_43_4F_52_50_4D_47


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


def load_migrations(directory: Path | None = None) -> list[Migration]:
    """Every migration file in version order. Raises ValueError on a duplicate version."""
    directory = directory or Path(__file__).parent
    found: dict[int, Migration] = {}
    for path in sorted(directory.glob("*.sql")):
        m = _FILE.match(path.name)
        if m is None:
            raise ValueError(f"bad migration file name {path.name!r} (want NNNN_name.sql)")
        version = int(m.group(1))
        if version in found:
            raise ValueError(f"duplicate migration version {version}")
        found[version] = Migration(version, m.group(2), path.read_text(encoding="utf-8"))
    return [found[v] for v in sorted(found)]


def applied_versions(conn: Any) -> list[int]:
    rows = conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
    return [int(r["version"] if isinstance(r, dict) else r[0]) for r in rows]


def apply_migrations(conn: Any, migrations: list[Migration] | None = None) -> list[int]:
    """Apply every pending migration on `conn` (a psycopg Connection in autocommit mode).
    Returns the versions applied by this call (empty when the schema is current)."""
    migrations = load_migrations() if migrations is None else migrations
    applied: list[int] = []
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_KEY,))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version INTEGER PRIMARY KEY,"
            " name TEXT NOT NULL,"
            " applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
        done = set(applied_versions(conn))
        for mig in migrations:
            if mig.version in done:
                continue
            conn.execute(mig.sql)  # no parameters: multi-statement scripts are allowed
            conn.execute("INSERT INTO schema_migrations (version, name) VALUES (%s, %s)",
                         (mig.version, mig.name))
            applied.append(mig.version)
    return applied
