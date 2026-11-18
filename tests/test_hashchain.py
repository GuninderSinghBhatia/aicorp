"""V5 Phase 0: hash-chained audit log in the SQLite event log (bus/hashchain.py)."""

from __future__ import annotations

import sqlite3

from aicorp.bus.hashchain import GENESIS, chain_hash, verify
from aicorp.bus.store import SqliteStore
from aicorp.models.events import EventType


def test_events_are_chained_per_run_and_verify(tmp_path) -> None:
    store = SqliteStore(tmp_path / "a.sqlite")
    for i in range(3):
        store.events.emit("R1", EventType.MEMO_SENT, "a", payload={"i": i, "x": 1.5})
        store.events.emit("R2", EventType.TOOL_CALL, "b", payload={"i": i})
    for run in ("R1", "R2"):
        events = store.events.query(run)
        hashes = store.events.hashes(run)
        assert hashes[0][1] == GENESIS
        assert all(hashes[i][1] == hashes[i - 1][2] for i in range(1, len(hashes)))
        assert verify(events, hashes) == (True, None, "ok")
        assert hashes[0][2] == chain_hash(GENESIS, events[0])


def test_tampering_is_detected(tmp_path) -> None:
    path = tmp_path / "a.sqlite"
    store = SqliteStore(path)
    for i in range(3):
        store.events.emit("R1", EventType.MEMO_SENT, "a", payload={"i": i})
    store.db.close() if hasattr(store, "db") else None
    conn = sqlite3.connect(path)
    conn.execute("DROP TRIGGER events_no_update")  # what an attacker with file access does
    conn.execute("UPDATE events SET payload_json = '{\"i\": 99}' WHERE seq = 2")
    conn.commit()
    conn.close()
    store = SqliteStore(path)
    ok, bad, why = verify(store.events.query("R1"), store.events.hashes("R1"))
    assert not ok and bad == 2 and "content" in why
