"""SqliteEventLog: append/emit/query/subscribe, append-only triggers, concurrency."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from aicorp.bus.store import SqliteStore
from aicorp.models.events import Event, EventType


@pytest.fixture
def store(tmp_path: Path) -> Iterator[SqliteStore]:
    s = SqliteStore(tmp_path / "aicorp.db")
    yield s
    s.close()


def test_append_assigns_increasing_seq_and_round_trips(store: SqliteStore) -> None:
    ts = datetime(2026, 11, 15, 12, 30, 1, 123456, tzinfo=UTC)
    e = Event(company_id="r1", run_id="r1", type=EventType.TOOL_CALL, actor_id="a1",
              target_id="t1", payload={"tool": "write_file", "args": {"path": "x.py"}, "n": [1, 2]},
              tokens_in=3, tokens_out=4, cost_usd=0.5, parent_event_id="p1", ts=ts, seq=999)
    first = store.events.append(e)
    second = store.events.emit("r1", EventType.LLM_CALL, "a1")
    assert first.seq is not None and second.seq is not None
    assert second.seq > first.seq
    [got, _] = store.events.query("r1")
    assert got == first  # full pydantic round-trip, seq assigned by the DB (999 ignored)
    assert got.ts == ts and got.ts.tzinfo is not None


def test_emit_sets_company_id_to_run_id_and_defaults(store: SqliteStore) -> None:
    e = store.events.emit("r9", EventType.HUMAN_REPLY, "owner", payload=None)
    assert e.company_id == "r9" and e.payload == {} and e.cost_usd == 0.0
    assert store.events.query("r9")[0].id == e.id


def test_query_filters(store: SqliteStore) -> None:
    log = store.events
    log.emit("r1", EventType.LLM_CALL, "a")
    log.emit("r2", EventType.LLM_CALL, "a")
    t = log.emit("r1", EventType.TOOL_CALL, "a")
    log.emit("r1", EventType.TOOL_DENIED, "a")
    log.emit("r1", EventType.LLM_CALL, "a")

    assert [e.run_id for e in log.query()] == ["r1", "r2", "r1", "r1", "r1"]
    assert len(log.query("r1")) == 4
    assert [e.type for e in log.query("r1", types=[EventType.TOOL_CALL, EventType.TOOL_DENIED])] \
        == [EventType.TOOL_CALL, EventType.TOOL_DENIED]
    assert log.query("r1", types=[]) == []
    assert [e.type for e in log.query("r1", after_seq=t.seq or 0)] \
        == [EventType.TOOL_DENIED, EventType.LLM_CALL]
    assert len(log.query("r1", limit=2)) == 2
    assert [e.seq for e in log.query("r1", limit=2)] == [e.seq for e in log.query("r1")[:2]]
    assert len(log.query("r1", limit=None)) == 4
    assert log.query("nope") == []
    seqs = [e.seq or 0 for e in log.query()]
    assert seqs == sorted(seqs)


def test_events_are_append_only(store: SqliteStore) -> None:
    store.events.emit("r1", EventType.LLM_CALL, "a")
    conn = store.db.conn
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE events SET actor_id = 'evil'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM events")
    assert store.events.query("r1")[0].actor_id == "a"


def test_subscribe_drains_backlog_then_stops(store: SqliteStore) -> None:
    for _ in range(3):
        store.events.emit("r1", EventType.LLM_CALL, "a")
    store.events.emit("r2", EventType.LLM_CALL, "a")
    got = list(store.events.subscribe("r1", poll_interval_s=0.01, stop=lambda: True))
    assert len(got) == 3 and all(e.run_id == "r1" for e in got)
    after = list(store.events.subscribe("r1", after_seq=got[0].seq or 0, poll_interval_s=0.01,
                                        stop=lambda: True))
    assert [e.seq for e in after] == [e.seq for e in got[1:]]


def test_subscribe_sees_new_events_and_ends_on_stop(store: SqliteStore) -> None:
    done = threading.Event()

    def writer() -> None:
        for _ in range(5):
            store.events.emit("r1", EventType.MEMO_SENT, "a")
        done.set()

    received: list[Event] = []
    t = threading.Thread(target=writer)
    t.start()
    for e in store.events.subscribe("r1", poll_interval_s=0.01,
                                    stop=lambda: done.is_set() and len(received) >= 5):
        received.append(e)
    t.join()
    assert len(received) == 5
    assert [e.seq for e in received] == sorted({e.seq for e in received})


def test_subscribe_without_stop_keeps_polling(store: SqliteStore) -> None:
    it = store.events.subscribe("r1", poll_interval_s=0.01)
    store.events.emit("r1", EventType.LLM_CALL, "a")
    assert next(it).type == EventType.LLM_CALL
    store.events.emit("r1", EventType.TOOL_CALL, "a")
    assert next(it).type == EventType.TOOL_CALL  # waited across an empty poll


def test_concurrent_appends_no_lost_or_duplicate_seq(store: SqliteStore) -> None:
    n_threads, per = 8, 50

    def work(i: int) -> None:
        for j in range(per):
            store.events.emit("r1", EventType.LLM_CALL, f"a{i}", payload={"j": j})

    threads = [threading.Thread(target=work, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    seqs = [e.seq for e in store.events.query("r1")]
    assert len(seqs) == n_threads * per
    assert len(set(seqs)) == len(seqs)
    assert seqs == list(range(1, n_threads * per + 1))


def test_concurrent_appends_from_two_connections(tmp_path: Path) -> None:
    a, b = SqliteStore(tmp_path / "x.db"), SqliteStore(tmp_path / "x.db")
    try:
        def work(s: SqliteStore) -> None:
            for _ in range(40):
                s.events.emit("r1", EventType.LLM_CALL, "a")

        threads = [threading.Thread(target=work, args=(s,)) for s in (a, b, a, b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        seqs = [e.seq for e in a.events.query("r1")]
        assert seqs == list(range(1, 161))
        assert [e.seq for e in b.events.query("r1")] == seqs
    finally:
        a.close()
        b.close()
