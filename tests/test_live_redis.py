"""Cloud stack Task 1: the Redis live layer (bus/live.py).

Redis only carries "something new up to seq N" for event streams, the kill-switch mirror
and worker wake-ups; the event log stays the source of truth. These tests use fakeredis
(a dev dependency) and skip without it, except the one that checks the no-Redis path.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time

import pytest

from aicorp.bus import live as live_mod
from aicorp.bus.live import NullLive, RedisLive, open_live
from aicorp.config import Settings
from aicorp.models.events import EventType


def _fakeredis():
    return pytest.importorskip("fakeredis")


@pytest.fixture
def server(monkeypatch):
    fakeredis = _fakeredis()
    srv = fakeredis.FakeServer()
    monkeypatch.setattr(live_mod, "_redis_from_url",
                        lambda url: fakeredis.FakeRedis(server=srv, decode_responses=True))
    return srv


def _settings(tmp_path, **kw) -> Settings:
    s = Settings(home=tmp_path / "home", **kw)
    s.ensure_dirs()
    return s


def _store(tmp_path):
    from aicorp.bus.store import SqliteStore
    from aicorp.models.run import Run

    store = SqliteStore(tmp_path / "events.db")
    run = store.create_run(Run(goal="g", company_budget_usd=1.0))
    return store, run.id


async def _collect(store, run_id, live, *, want: int, poll_s: float, timeout_s: float):
    from aicorp.api.app import event_stream

    seen: list[int] = []
    started = time.monotonic()
    agen = event_stream(store, run_id, 0, poll_s, live=live)
    try:
        while len(seen) < want and time.monotonic() - started < timeout_s:
            frame = await asyncio.wait_for(agen.__anext__(), timeout_s)
            for line in frame.splitlines():
                if line.startswith("id: "):
                    seen.append(int(line[4:]))
    finally:
        await agen.aclose()
    return seen


def _emit_later(store, run_id, n: int, *, delay_s: float, between_s: float = 0.0,
                before_each=None) -> threading.Thread:
    def go() -> None:
        time.sleep(delay_s)
        for i in range(n):
            if before_each is not None:
                before_each(i)
            store.events.emit(run_id, EventType.MEMO_SENT, "a", payload={"i": i})
            time.sleep(between_s)

    t = threading.Thread(target=go, daemon=True)
    t.start()
    return t


def test_open_live_without_url_is_null(tmp_path):
    assert isinstance(open_live(_settings(tmp_path)), NullLive)


def test_publish_wakes_stream(tmp_path, server):
    """With Redis the stream wakes on publish, not on its (here 10 s) poll interval."""
    live = open_live(_settings(tmp_path, redis_url="redis://fake/0"))
    assert isinstance(live, RedisLive)
    store, run_id = _store(tmp_path)
    store.events.live = live
    first = store.events.query(run_id)[-1].seq
    t = _emit_later(store, run_id, 1, delay_s=0.5)
    started = time.monotonic()
    seen = asyncio.run(_collect(store, run_id, live, want=len(store.events.query(run_id)) + 1,
                                poll_s=10.0, timeout_s=8.0))
    t.join()
    assert seen[-1] > first
    assert time.monotonic() - started < 5.0


def test_stream_survives_redis_drop(tmp_path, server):
    """Redis goes away mid-stream: events still arrive once each, in seq order, by polling."""
    live = open_live(_settings(tmp_path, redis_url="redis://fake/0"))
    store, run_id = _store(tmp_path)
    store.events.live = live
    base = len(store.events.query(run_id))

    def drop(i: int) -> None:
        if i == 2:
            server.connected = False

    t = _emit_later(store, run_id, 6, delay_s=0.3, between_s=0.05, before_each=drop)
    seen = asyncio.run(_collect(store, run_id, live, want=base + 6, poll_s=0.2,
                                timeout_s=10.0))
    t.join()
    expected = [e.seq for e in store.events.query(run_id)]
    assert seen == expected  # no gap, no duplicate
    live.publish(run_id, 999)  # Redis still down: never raises
    assert live.get_flag("aicorp:kill:x") is None


def test_killswitch_crosses_processes(tmp_path, server):
    """Two Services on one Redis and one SQLite file: a kill engaged in one is seen by the
    other through the Redis flag, before any database read."""
    from aicorp.runtime.fake_llm import FakeLLM
    from aicorp.services import build_services

    a = build_services(_settings(tmp_path, redis_url="redis://fake/0"), llm=FakeLLM())
    b = build_services(_settings(tmp_path, redis_url="redis://fake/0"), llm=FakeLLM())
    from aicorp.models.run import Run

    run = a.store.create_run(Run(goal="g", company_budget_usd=1.0))
    assert not b.killswitch.is_engaged(run.id)
    a.killswitch.engage(run.id, reason="test")
    assert b.live.get_flag(f"aicorp:kill:{run.id}") == "1"

    def no_db(*_a, **_k):
        raise AssertionError("the Redis flag should answer first")

    b.store.is_killed = no_db  # type: ignore[method-assign]
    assert b.killswitch.is_engaged(run.id)


def test_no_redis_installed_uses_null_live(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "redis", None)  # import redis -> ImportError
    live = open_live(_settings(tmp_path, redis_url="redis://localhost:6379/0"))
    assert isinstance(live, NullLive)
    live.publish("r", 1)
    assert live.get_flag("k") is None
    assert live.wait("r", 0, 0.01) is False


def test_worker_wakeup(tmp_path, server):
    live = open_live(_settings(tmp_path, redis_url="redis://fake/0"))
    assert live.wait_job(0.1) is False
    live.notify_job()
    assert live.wait_job(1.0) is True


def test_publish_wakes_sync_wait(tmp_path, server):
    live = open_live(_settings(tmp_path, redis_url="redis://fake/0"))
    other = open_live(_settings(tmp_path, redis_url="redis://fake/0"))
    assert live.wait("r1", 5, 0.2) is False  # starts the listener
    threading.Timer(0.2, lambda: other.publish("r1", 6)).start()
    assert live.wait("r1", 5, 5.0) is True


def test_redis_url_from_env(monkeypatch):
    monkeypatch.setenv("AICORP_REDIS_URL", "redis://redis:6379/0")
    assert Settings.from_env().redis_url == "redis://redis:6379/0"
