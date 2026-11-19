"""Hash-chained audit log (Part C 2.3, V5). FROZEN (Phase 0, implemented by the Lead).

Every event row stores `prev_hash` and `hash = sha256(prev_hash + canonical(event))`, chained
PER RUN in seq order; the first event of a run uses GENESIS as prev_hash. Changing,
removing or re-ordering any stored event breaks the chain from that point on, which
`aicorp audit <run_id>` (security/audit.py) detects by recomputing it.

Both stores (SQLite, Postgres) compute the hash with these functions inside the same
transaction that inserts the event, reading the run's latest hash first. canonical() is
defined on the Event model with normalised values, so a stored-then-read event hashes to
the same bytes as the event that was written.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from pydantic_core import to_jsonable_python

from aicorp.models.events import Event

GENESIS = "0" * 64


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def _plain(value: Any) -> Any:
    # The JSON round trip the stores apply to payloads (so ints/floats/strings match).
    return json.loads(json.dumps(to_jsonable_python(value)))


def canonical(event: Event) -> bytes:
    """Stable bytes for an event: every field except seq (assigned by the store) and the
    hash columns, sorted keys, compact separators, UTF-8."""
    body = {
        "id": event.id,
        "ts": _iso(event.ts),
        "company_id": event.company_id,
        "run_id": event.run_id,
        "type": str(event.type),
        "actor_id": event.actor_id,
        "target_id": event.target_id,
        "payload": _plain(event.payload),
        "tokens_in": int(event.tokens_in),
        "tokens_out": int(event.tokens_out),
        "cost_usd": float(event.cost_usd),
        "parent_event_id": event.parent_event_id,
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def chain_hash(prev_hash: str, event: Event) -> str:
    return hashlib.sha256(prev_hash.encode("ascii") + canonical(event)).hexdigest()


def verify(events: list[Event], hashes: list[tuple[int, str | None, str | None]]
           ) -> tuple[bool, int | None, str]:
    """Recompute the chain for one run. events in seq order; hashes = [(seq, prev_hash,
    hash)] for the same rows (EventLog.hashes). Returns (ok, first bad seq, reason)."""
    stored = {seq: (prev, h) for seq, prev, h in hashes}
    prev = GENESIS
    if len(stored) != len(events):
        return False, None, "event count differs from the stored hash count"
    for event in events:
        seq = event.seq or 0
        if seq not in stored:
            return False, seq, "no stored hash for this event"
        s_prev, s_hash = stored[seq]
        if s_hash is None:
            return False, seq, "event has no hash (written before V5)"
        if s_prev != prev:
            return False, seq, "prev_hash does not match the previous event's hash"
        expect = chain_hash(prev, event)
        if s_hash != expect:
            return False, seq, "hash does not match the event's content"
        prev = s_hash
    return True, None, "ok"
