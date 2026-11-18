"""Postgres store (V5 stream S1 implements). FROZEN interface: PostgresStore(url) implements
aicorp.bus.contracts.Store exactly like SqliteStore (same semantics, events in the same
transaction as the change they record, append-only events enforced in the database, the
V5 hash chain via bus/hashchain.py), with schema migrations in bus/migrations/.
"""

from __future__ import annotations


class PostgresStore:
    def __init__(self, url: str) -> None:
        raise NotImplementedError("PostgresStore arrives with V5 stream S1")
