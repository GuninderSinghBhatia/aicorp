"""Append-only event log on SQLite. S1 Data implements bus.contracts.EventLog."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from typing import Any

from aicorp.bus.hashchain import GENESIS, chain_hash
from aicorp.bus.sqlite_db import SqliteDb, to_iso, to_json
from aicorp.models.events import Event, EventType
from aicorp.observability.spans import stamp_span

_COLUMNS = (
    "id, ts, company_id, run_id, type, actor_id, target_id, payload_json, "
    "tokens_in, tokens_out, cost_usd, parent_event_id"
)


def _row_to_event(row: sqlite3.Row) -> Event:
    return Event.model_validate({
        "id": row["id"],
        "seq": row["seq"],
        "ts": row["ts"],
        "company_id": row["company_id"],
        "run_id": row["run_id"],
        "type": row["type"],
        "actor_id": row["actor_id"],
        "target_id": row["target_id"],
        "payload": json.loads(row["payload_json"]),
        "tokens_in": row["tokens_in"],
        "tokens_out": row["tokens_out"],
        "cost_usd": row["cost_usd"],
        "parent_event_id": row["parent_event_id"],
    })


class SqliteEventLog:
    """Implements aicorp.bus.contracts.EventLog.

    Shares the SqliteDb (connection + lock) of its SqliteStore. append() joins the caller's
    open transaction if there is one, so Store mutations and their events commit together.
    """

    def __init__(self, db: SqliteDb) -> None:
        self._db = db
        self.live: Any = None  # bus/live.py Live, set by build_services

    def append(self, event: Event) -> Event:
        """Persist and return the event with `seq` assigned (any seq passed in is ignored).
        V5: also stores prev_hash / hash, chained per run (bus/hashchain.py), computed in
        the same write transaction."""
        event = stamp_span(event)  # observability: link to the open span, if any
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT hash FROM events WHERE run_id = ? ORDER BY seq DESC LIMIT 1",
                (event.run_id,)).fetchone()
            prev = (row[0] if row is not None and row[0] else GENESIS)
            digest = chain_hash(prev, event)
            cur = conn.execute(
                f"INSERT INTO events ({_COLUMNS}, prev_hash, hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    event.id,
                    to_iso(event.ts),
                    event.company_id,
                    event.run_id,
                    str(event.type),
                    event.actor_id,
                    event.target_id,
                    to_json(event.payload),
                    event.tokens_in,
                    event.tokens_out,
                    event.cost_usd,
                    event.parent_event_id,
                    prev,
                    digest,
                ),
            )
            stored = event.model_copy(update={"seq": cur.lastrowid})
        if self.live is not None:  # cloud stack: wake streams (bus/live.py)
            self.live.publish(stored.run_id, stored.seq or 0)
        return stored

    def hashes(self, run_id: str) -> list[tuple[int, str | None, str | None]]:
        """[(seq, prev_hash, hash)] of the run's events in seq order (V5 audit)."""
        rows = self._db.fetchall(
            "SELECT seq, prev_hash, hash FROM events WHERE run_id = ? ORDER BY seq", (run_id,))
        return [(int(r["seq"]), r["prev_hash"], r["hash"]) for r in rows]

    def emit(
        self,
        run_id: str,
        type: EventType,
        actor_id: str,
        *,
        target_id: str | None = None,
        payload: dict[str, Any] | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: float = 0.0,
        parent_event_id: str | None = None,
    ) -> Event:
        return self.append(Event(
            company_id=run_id, run_id=run_id, type=type, actor_id=actor_id,
            target_id=target_id, payload=payload or {}, tokens_in=tokens_in,
            tokens_out=tokens_out, cost_usd=cost_usd, parent_event_id=parent_event_id,
        ))

    def query(
        self,
        run_id: str | None = None,
        *,
        types: Sequence[EventType] | None = None,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> list[Event]:
        if types is not None and len(types) == 0:
            return []
        where = ["seq > ?"]
        params: list[Any] = [after_seq]
        if run_id is not None:
            where.append("run_id = ?")
            params.append(run_id)
        if types is not None:
            where.append(f"type IN ({', '.join('?' for _ in types)})")
            params.extend(str(t) for t in types)
        sql = f"SELECT seq, {_COLUMNS} FROM events WHERE {' AND '.join(where)} ORDER BY seq"
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        return [_row_to_event(r) for r in self._db.fetchall(sql, tuple(params))]

    def subscribe(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        poll_interval_s: float = 0.5,
        stop: Callable[[], bool] | None = None,
    ) -> Iterator[Event]:
        """Poll by seq and yield new events. Each poll drains everything already written,
        then checks stop(); so stop=lambda: True yields the backlog and ends. With
        stop=None it polls until the caller stops iterating."""
        last = after_seq
        while True:
            batch = self.query(run_id, after_seq=last)
            for event in batch:
                last = event.seq or last
                yield event
            if stop is not None and stop():
                return
            if not batch:
                time.sleep(poll_interval_s)
