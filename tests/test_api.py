"""V4 API (stream S1): routes, ThreadRunController and the SSE stream, end to end on the
scripted fake company (no real LLM), a tmp AICORP home and the subprocess sandbox."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from aicorp.api import app as app_module
from aicorp.api.app import create_app, sse_frame
from aicorp.api.runner import ThreadRunController
from aicorp.api.server import server_url
from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL

WAIT_S = 60.0


@pytest.fixture
def api(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, ThreadRunController]]:
    monkeypatch.setenv("AICORP_SANDBOX", "subprocess")
    settings.sandbox = "subprocess"
    ctl = ThreadRunController(settings, fake=True, demo="todo")
    app = create_app(settings, fake=True, demo="todo", controller=ctl, poll_interval_s=0.02)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client, ctl


def _types(client: TestClient, run_id: str) -> list[str]:
    r = client.get(f"/api/runs/{run_id}/events")
    assert r.status_code == 200
    return [e["type"] for e in r.json()]


def _start(client: TestClient, ctl: ThreadRunController, goal: str = DEMO_GOAL) -> str:
    r = client.post("/api/runs", json={"goal": goal})
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["action"] == "start"
    run_id = body["run_id"]
    # The run row exists as soon as start returns (run.started emitted).
    assert client.get(f"/api/runs/{run_id}").status_code == 200
    assert ctl.wait_idle(run_id, WAIT_S)
    return run_id


def _status(client: TestClient, run_id: str) -> str:
    return client.get(f"/api/runs/{run_id}").json()["status"]


def _approve(client: TestClient, ctl: ThreadRunController, run_id: str) -> None:
    r = client.post(f"/api/runs/{run_id}/approve", json={"approved": True})
    assert r.status_code == 202, r.text
    assert r.json() == {"run_id": run_id, "action": "approve"}
    assert ctl.wait_idle(run_id, WAIT_S)


def _sse(client: TestClient, url: str, headers: dict[str, str] | None = None
         ) -> list[dict[str, Any]]:
    """Parse an SSE response into [{"id", "event", "data"}] messages."""
    with client.stream("GET", url, headers=headers or {}) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        text = "".join(r.iter_text())
    messages = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        msg: dict[str, Any] = {}
        for line in block.split("\n"):
            key, _, value = line.partition(": ")
            msg[key] = value
        msg["data"] = json.loads(msg["data"])
        messages.append(msg)
    return messages


# ---- basics -------------------------------------------------------------------------


def test_health(api: tuple[TestClient, ThreadRunController]) -> None:
    client, _ = api
    assert client.get("/api/health").json() == {
        "ok": True,
        "fake": True,
        "demo": "todo",
        "desktop": False,
    }


def test_unknown_run_is_404(api: tuple[TestClient, ThreadRunController]) -> None:
    client, _ = api
    for method, path in [("get", ""), ("get", "/events"), ("get", "/stream"), ("get", "/org"),
                         ("get", "/memos"), ("get", "/snapshot"), ("post", "/approve"),
                         ("post", "/say"), ("post", "/kill")]:
        kw = {"json": {"approved": True}} if method == "post" else {}
        r = getattr(client, method)(f"/api/runs/NOPE{path}", **kw)
        assert r.status_code == 404, (path, r.status_code, r.text)
        assert "detail" in r.json()


def test_validation_is_422(api: tuple[TestClient, ThreadRunController]) -> None:
    client, _ = api
    assert client.post("/api/runs", json={"goal": ""}).status_code == 422
    assert client.post("/api/runs", json={"goal": "x", "budget_usd": 0}).status_code == 422


def test_static_ui_served_at_root(api: tuple[TestClient, ThreadRunController]) -> None:
    client, _ = api
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert (app_module.UI_DIR / "index.html").read_text(encoding="utf-8") == r.text
    assert client.get("/api/health").status_code == 200  # the mount does not shadow /api


def test_sse_frame_format() -> None:
    assert sse_frame("memo.sent", '{"a": 1}', 42) == 'id: 42\nevent: memo.sent\ndata: {"a": 1}\n\n'
    assert sse_frame("ping", "{}") == "event: ping\ndata: {}\n\n"


def test_server_url() -> None:
    assert server_url("127.0.0.1", 8765) == "http://127.0.0.1:8765/"
    assert server_url("::1", 9000) == "http://[::1]:9000/"


# ---- the run lifecycle --------------------------------------------------------------


def test_start_approve_finish_with_409s(api: tuple[TestClient, ThreadRunController]) -> None:
    client, ctl = api
    run_id = _start(client, ctl)
    assert _status(client, run_id) == "awaiting_approval"
    types = _types(client, run_id)
    assert types[0] == "run.started"
    assert "org.proposed" in types and "human.interrupt" in types

    runs = client.get("/api/runs").json()
    assert [r["run_id"] for r in runs] == [run_id]
    assert runs[0]["goal"] == DEMO_GOAL and runs[0]["template"] == "code_company"
    assert runs[0]["killed"] is False and runs[0]["busy"] is False
    assert runs[0]["created_at"] is not None

    # No meeting seat while awaiting approval.
    assert client.post(f"/api/runs/{run_id}/say", json={"text": "hi"}).status_code == 409

    # Double approve: the second one hits the running action (Busy -> 409).
    r1 = client.post(f"/api/runs/{run_id}/approve", json={"approved": True})
    r2 = client.post(f"/api/runs/{run_id}/approve", json={"approved": True})
    assert r1.status_code == 202
    assert r2.status_code == 409
    assert ctl.wait_idle(run_id, WAIT_S)

    assert _status(client, run_id) == "finished"
    types = _types(client, run_id)
    assert "org.approved" in types and "test.verdict" in types
    assert types.count("run.finished") == 1
    # Not awaiting approval any more.
    assert client.post(f"/api/runs/{run_id}/approve", json={"approved": True}).status_code == 409

    org = client.get(f"/api/runs/{run_id}/org").json()
    assert {"ceo", "tester"} <= {a["name"] for a in org}
    memos = client.get(f"/api/runs/{run_id}/memos").json()
    assert memos and all(m["run_id"] == run_id for m in memos)

    # Snapshot: 501 until stream S4 merges bus.replay, then a CompanySnapshot.
    snap = client.get(f"/api/runs/{run_id}/snapshot")
    assert snap.status_code in (200, 501)
    if snap.status_code == 200:
        assert snap.json()["status"] == "finished"

    # Backlog paging.
    events = client.get(f"/api/runs/{run_id}/events").json()
    seqs = [e["seq"] for e in events]
    assert seqs == sorted(seqs)
    tail = client.get(f"/api/runs/{run_id}/events",
                      params={"after_seq": seqs[2], "limit": 3}).json()
    assert [e["seq"] for e in tail] == seqs[3:6]

    # ---- SSE on the finished run --------------------------------------------------
    msgs = _sse(client, f"/api/runs/{run_id}/stream")
    body, end = msgs[:-1], msgs[-1]
    assert end["event"] == "end" and end["data"] == {"status": "finished"} and "id" not in end
    assert [int(m["id"]) for m in body] == seqs
    assert [m["data"]["seq"] for m in body] == seqs
    assert [m["event"] for m in body] == [e["type"] for e in events]
    assert "run.finished" in [m["event"] for m in body]

    # Resume with Last-Event-ID, and with after_seq.
    mid = seqs[len(seqs) // 2]
    resumed = _sse(client, f"/api/runs/{run_id}/stream", headers={"Last-Event-ID": str(mid)})
    assert [int(m["id"]) for m in resumed[:-1]] == [s for s in seqs if s > mid]
    assert resumed[-1]["event"] == "end"
    resumed = _sse(client, f"/api/runs/{run_id}/stream?after_seq={mid}")
    assert [int(m["id"]) for m in resumed[:-1]] == [s for s in seqs if s > mid]
    # Resuming after the last event: just the end.
    assert [m["event"] for m in _sse(client, f"/api/runs/{run_id}/stream?after_seq={seqs[-1]}")
            ] == ["end"]

    # Kill on an ended run is a no-op.
    r = client.post(f"/api/runs/{run_id}/kill", json={})
    assert r.status_code == 200 and r.json() == {"run_id": run_id, "action": "kill"}
    assert "killswitch.engaged" not in _types(client, run_id)


def test_live_stream_follows_a_running_run(api: tuple[TestClient, ThreadRunController]) -> None:
    """Connect while the run is still working: events arrive live and the stream ends."""
    client, ctl = api
    run_id = _start(client, ctl)
    assert client.post(f"/api/runs/{run_id}/approve", json={"approved": True}).status_code == 202
    msgs = _sse(client, f"/api/runs/{run_id}/stream")
    assert ctl.wait_idle(run_id, WAIT_S)
    assert msgs[-1] == {"event": "end", "data": {"status": "finished"}}
    ids = [int(m["id"]) for m in msgs[:-1] if m["event"] != "ping"]
    assert ids == sorted(set(ids))
    assert ids == [e["seq"] for e in client.get(f"/api/runs/{run_id}/events").json()]


def test_kill_halts_the_run(api: tuple[TestClient, ThreadRunController]) -> None:
    client, ctl = api
    run_id = _start(client, ctl)
    assert _status(client, run_id) == "awaiting_approval"
    r = client.post(f"/api/runs/{run_id}/kill", json={"reason": "test kill"})
    assert r.status_code == 200
    kills = [e for e in client.get(f"/api/runs/{run_id}/events").json()
             if e["type"] == "killswitch.engaged"]
    assert len(kills) == 1 and kills[0]["payload"]["reason"] == "test kill"
    assert client.get(f"/api/runs/{run_id}").json()["killed"] is True
    # Idempotent: a second kill emits nothing new.
    client.post(f"/api/runs/{run_id}/kill", json={})
    assert _types(client, run_id).count("killswitch.engaged") == 1

    # Parked at the approval gate with no action running: the kill ends it right away.
    assert _status(client, run_id) == "halted"
    failed = [e for e in client.get(f"/api/runs/{run_id}/events").json()
              if e["type"] == "run.failed"]
    assert failed and failed[-1]["payload"] == {"status": "halted", "reason": "killswitch"}
    assert client.post(f"/api/runs/{run_id}/approve", json={"approved": True}).status_code == 409
    msgs = _sse(client, f"/api/runs/{run_id}/stream")
    assert msgs[-1] == {"event": "end", "data": {"status": "halted"}}


def test_kill_at_a_meeting_seat_halts_the_run(
        settings: Settings, api: tuple[TestClient, ThreadRunController]) -> None:
    """A run waiting on the owner's meeting seat makes no LLM call, so no gate check would
    ever stop it: kill must end it as halted itself (found in the V4 browser demo)."""
    client, ctl = api
    settings.meeting_triggers = ["after_planning"]
    run_id = _start(client, ctl)
    _approve(client, ctl, run_id)
    assert _status(client, run_id) == "running"
    assert client.post(f"/api/runs/{run_id}/kill", json={}).status_code == 200
    assert _status(client, run_id) == "halted"
    assert client.post(f"/api/runs/{run_id}/say", json={"skip": True}).status_code == 409


def test_kill_while_an_action_runs(api: tuple[TestClient, ThreadRunController]) -> None:
    """kill never waits for the action lock: the running approve stops at its next gate."""
    client, ctl = api
    run_id = _start(client, ctl)
    assert client.post(f"/api/runs/{run_id}/approve", json={"approved": True}).status_code == 202
    t0 = time.monotonic()
    assert client.post(f"/api/runs/{run_id}/kill", json={}).status_code == 200
    assert time.monotonic() - t0 < 5.0
    assert ctl.wait_idle(run_id, WAIT_S)
    status = _status(client, run_id)
    # The demo is fast: the kill may land after it already finished.
    assert status in ("halted", "finished")
    if status == "halted":
        assert "killswitch.engaged" in _types(client, run_id)


def test_meeting_say_then_skip_meetings(settings: Settings,
                                        api: tuple[TestClient, ThreadRunController]) -> None:
    client, ctl = api
    settings.meeting_triggers = ["after_planning", "before_delivery"]
    run_id = _start(client, ctl)
    _approve(client, ctl, run_id)
    # approve stops at the first meeting seat (like `aicorp approve` without a TTY).
    assert _status(client, run_id) == "running"
    interrupts = [e for e in client.get(f"/api/runs/{run_id}/events").json()
                  if e["type"] == "human.interrupt"]
    assert interrupts[-1]["payload"]["kind"] == "meeting"
    # Approving now is the wrong state.
    assert client.post(f"/api/runs/{run_id}/approve", json={"approved": True}).status_code == 409

    r = client.post(f"/api/runs/{run_id}/say",
                    json={"text": "Keep it to one file please", "source": "voice"})
    assert r.status_code == 202 and r.json() == {"run_id": run_id, "action": "say"}
    assert ctl.wait_idle(run_id, WAIT_S)
    owner_lines = [e for e in client.get(f"/api/runs/{run_id}/events").json()
                   if e["type"] == "meeting.message" and e["actor_id"] == "owner"]
    assert [e["payload"]["text"] for e in owner_lines] == ["Keep it to one file please"]

    if _status(client, run_id) != "finished":
        r = client.post(f"/api/runs/{run_id}/say", json={"skip": True, "skip_meetings": True})
        assert r.status_code == 202
        assert ctl.wait_idle(run_id, WAIT_S)
    assert _status(client, run_id) == "finished"
    types = _types(client, run_id)
    assert "test.verdict" in types and types.count("meeting.decision") >= 1
    # No seat left.
    assert client.post(f"/api/runs/{run_id}/say", json={"skip": True}).status_code == 409


def test_stream_pings_while_idle_then_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    """event_stream on a stub store: pings while nothing happens, ends once the run is over
    and the action is idle, after draining the events written meanwhile."""
    import asyncio
    from types import SimpleNamespace

    from aicorp.api.app import event_stream
    from aicorp.models.events import Event, EventType

    monkeypatch.setattr(app_module, "SSE_PING_S", 0.0)
    state = {"polls": 0}
    final = Event(seq=7, run_id="R", company_id="R", type=EventType.RUN_FINISHED,
                  actor_id="system", payload={"reason": "done"})

    def query(run_id: str, *, after_seq: int = 0, **_: Any) -> list[Event]:
        state["polls"] += 1
        return [final] if state["polls"] == 4 and after_seq < 7 else []

    def get_run(run_id: str) -> Any:
        return SimpleNamespace(status="finished" if state["polls"] >= 4 else "running")

    store = SimpleNamespace(events=SimpleNamespace(query=query), get_run=get_run)

    async def collect() -> list[str]:
        return [f async for f in event_stream(store, "R", 0, 0.001)]  # type: ignore[arg-type]

    frames = asyncio.run(collect())
    assert frames[0] == "event: ping\ndata: {}\n\n"
    assert any(f.startswith("id: 7\nevent: run.finished\n") for f in frames)
    assert frames[-1] == 'event: end\ndata: {"status": "finished"}\n\n'


def test_start_crash_before_the_run_exists_is_500(
        api: tuple[TestClient, ThreadRunController], monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = api

    def boom(*_: Any, **__: Any) -> Any:
        raise RuntimeError("provider down")

    monkeypatch.setattr("aicorp.cli.services_for", boom)
    r = client.post("/api/runs", json={"goal": "anything"})
    assert r.status_code == 500 and "could not be started" in r.json()["detail"]
    assert client.get("/api/runs").json() == []


# ---- V4 review: the local no-auth server only trusts the owner ------------------------


def test_foreign_host_is_refused(api: tuple[TestClient, ThreadRunController]) -> None:
    """DNS rebinding: a hostile page re-resolved to 127.0.0.1 still sends its own Host."""
    client, _ = api
    r = client.get("/api/runs", headers={"host": "evil.example:8765"})
    assert r.status_code == 400
    assert client.get("/api/runs", headers={"host": "localhost:8765"}).status_code == 200
    assert client.get("/api/runs", headers={"host": "[::1]:8765"}).status_code == 200


def test_cross_origin_and_non_json_posts_are_refused(
        api: tuple[TestClient, ThreadRunController]) -> None:
    client, ctl = api
    run_id = _start(client, ctl)
    url = f"/api/runs/{run_id}"
    # A cross-site "simple" form post (no preflight in a browser): refused.
    r = client.post(f"{url}/approve", content=b"",
                    headers={"origin": "http://evil.example",
                             "content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 403
    r = client.post(f"{url}/kill", content=b"", headers={"content-type": "text/plain"})
    assert r.status_code == 415
    r = client.post(f"{url}/kill", json={}, headers={"origin": "http://evil.example"})
    assert r.status_code == 403
    # An empty JSON body never approves.
    assert client.post(f"{url}/approve", json={}).status_code == 422
    assert _status(client, run_id) == "awaiting_approval"
    assert "killswitch.engaged" not in _types(client, run_id)
    # The owner's own tab (same origin) still works.
    r = client.post(f"{url}/approve", json={"approved": True},
                    headers={"origin": "http://127.0.0.1:8765"})
    assert r.status_code == 202


@pytest.mark.parametrize("budget", [1e309, -1, 0, 1000.5])
def test_budget_must_be_finite_and_bounded(api: tuple[TestClient, ThreadRunController],
                                           budget: float) -> None:
    """inf would switch the company cap and the 80% hiring freeze off."""
    client, _ = api
    body = '{"goal": "x", "budget_usd": %s}' % ("1e309" if budget == 1e309 else budget)
    r = client.post("/api/runs", content=body.encode(),
                    headers={"content-type": "application/json"})
    assert r.status_code == 422


def test_kill_mid_action_halts_with_no_llm_call_after_it(
        monkeypatch: pytest.MonkeyPatch, api: tuple[TestClient, ThreadRunController]) -> None:
    """Every fake LLM call is slowed down, so the kill always lands while approve runs."""
    from aicorp.runtime import fake_llm

    real_call = fake_llm.FakeLLM.call

    def slow_call(self: Any, *a: Any, **kw: Any) -> Any:
        time.sleep(0.15)
        return real_call(self, *a, **kw)

    monkeypatch.setattr(fake_llm.FakeLLM, "call", slow_call)
    client, ctl = api
    run_id = _start(client, ctl)
    assert client.post(f"/api/runs/{run_id}/approve", json={"approved": True}).status_code == 202
    time.sleep(0.5)
    assert ctl.busy(run_id)
    assert client.post(f"/api/runs/{run_id}/kill", json={}).status_code == 200
    assert ctl.wait_idle(run_id, WAIT_S)
    assert _status(client, run_id) == "halted"
    events = client.get(f"/api/runs/{run_id}/events").json()
    kill_seq = next(e["seq"] for e in events if e["type"] == "killswitch.engaged")
    # An LLM call already in flight may finish; none STARTS after the kill (the gate).
    late = [e for e in events if e["type"] == "llm.call" and e["seq"] > kill_seq]
    assert len(late) <= 1
    assert [e["type"] for e in events].count("run.failed") == 1
