"""Traces from the event log (docs/observability.md): work spans, the trace fold (tree,
edges, spans, cost, failures, loops), agent activity, `aicorp trace`, /api/traces and
JSON log ids. Fake LLM only."""

from __future__ import annotations

import json
import logging
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from aicorp import cli
from aicorp.config import Settings
from aicorp.demo import FREEZE_DEMO_BUDGET_USD, V2_DEMO_GOAL
from aicorp.errors import NotFound
from aicorp.models.events import Event, EventType
from aicorp.models.org import utcnow
from aicorp.observability import spans
from aicorp.observability.trace import agent_activity, build_trace, filter_events, format_trace
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.services import build_services
from tests.fakes import InMemoryEventLog

# ---- work spans ------------------------------------------------------------------------


def _log() -> InMemoryEventLog:
    return InMemoryEventLog(threading.RLock())


def test_span_brackets_work_and_stamps_events_written_inside() -> None:
    log = _log()
    with spans.work_span(log, "r1", "agent_turn", actor_id="a1", superstep=3) as span:
        inner = log.emit("r1", EventType.TOOL_CALL, "a1", payload={"tool": "x", "ok": True})
        other_run = log.emit("r2", EventType.TOOL_CALL, "a1")
        explicit = log.emit("r1", EventType.TOOL_CALL, "a1", parent_event_id="keep-me")
    after = log.emit("r1", EventType.TOOL_CALL, "a1")
    started, _, _, _, ended, _ = log.query()
    assert started.type == EventType.SPAN_STARTED and started.id == span.id
    assert started.parent_event_id is None
    assert started.payload == {"name": "agent_turn", "superstep": 3}
    assert inner.parent_event_id == span.id
    assert other_run.parent_event_id is None  # another run's events are never stamped
    assert explicit.parent_event_id == "keep-me"
    assert after.parent_event_id is None  # the span is closed
    assert ended.type == EventType.SPAN_ENDED and ended.parent_event_id == span.id
    assert ended.payload["status"] == "ok" and ended.payload["duration_ms"] >= 0
    assert spans.current() is None


def test_nested_span_points_at_its_parent_and_errors_are_recorded() -> None:
    log = _log()
    with pytest.raises(ValueError):
        with spans.work_span(log, "r1", "tester_run") as outer:
            with spans.work_span(log, "r1", "agent_turn", actor_id="a"):
                raise ValueError("boom sk-ant-api03-SECRETSECRETSECRETSECRET")
    by_type: dict[str, list[Event]] = {}
    for e in log.query():
        by_type.setdefault(str(e.type), []).append(e)
    inner_start = by_type["span.started"][1]
    assert inner_start.parent_event_id == outer.id
    inner_end, outer_end = by_type["span.ended"]
    assert inner_end.payload["status"] == "error"
    assert inner_end.payload["error_type"] == "ValueError"
    assert "SECRETSECRET" not in inner_end.payload["error"]  # redacted
    assert outer_end.payload["status"] == "error"


def test_graph_interrupt_ends_the_span_as_interrupted() -> None:
    class GraphInterrupt(Exception):  # noqa: N818 - matches LangGraph's class name
        pass

    log = _log()
    with pytest.raises(GraphInterrupt), spans.work_span(log, "r1", "meeting"):
        raise GraphInterrupt()
    assert log.query()[-1].payload["status"] == "interrupted"


def test_a_broken_event_log_never_breaks_the_work() -> None:
    class Broken:
        def emit(self, *a: Any, **k: Any) -> Event:
            raise RuntimeError("db down")

    with spans.work_span(Broken(), "r1", "agent_turn") as span:  # type: ignore[arg-type]
        assert span.id == ""
    assert spans.current() is None


# ---- the trace fold --------------------------------------------------------------------


class _Run:
    """Hand-made event log of one run."""

    def __init__(self) -> None:
        self.events: list[Event] = []
        self.t0 = utcnow()

    def add(self, type_: EventType, actor: str, target: str | None = None,
            parent: str | None = None, **kw: Any) -> Event:
        n = len(self.events) + 1
        e = Event(seq=n, ts=self.t0 + timedelta(seconds=n), company_id="run1", run_id="run1",
                  type=type_, actor_id=actor, target_id=target, parent_event_id=parent,
                  payload=kw.pop("payload", {}), **kw)
        self.events.append(e)
        return e

    def hire(self, aid: str, name: str, role: str, parent: str | None, by: str = "system",
             team: str = "eng") -> None:
        self.add(EventType.AGENT_HIRED, by, aid,
                 payload={"name": name, "role": role, "team": team, "parent_id": parent,
                          "model": "claude-plan:sonnet"})

    def memo(self, frm: str, to: str, subject: str, parent: str | None = None) -> None:
        self.add(EventType.MEMO_SENT, frm, to, parent,
                 payload={"memo_id": f"m{len(self.events)}", "kind": "task", "subject": subject})


def _company() -> _Run:
    r = _Run()
    r.add(EventType.RUN_STARTED, "owner", payload={"goal": "build a todo app",
                                                   "template": "code_company"})
    r.hire("ceo", "CEO", "ceo", None)
    r.hire("pl", "Planner", "planner", "ceo", by="ceo")
    r.hire("b1", "Builder-1", "builder", "ceo", by="ceo")
    r.hire("b2", "Builder-2", "builder", "ceo", by="ceo")
    r.memo("owner", "ceo", "the goal")
    r.memo("ceo", "b1", "build the API")  # delegate
    s = r.add(EventType.SPAN_STARTED, "b1", payload={"name": "agent_turn",
                                                       "agent_name": "Builder-1"})
    r.add(EventType.LLM_CALL, "b1", parent=s.id, tokens_in=100, tokens_out=50, cost_usd=0.02,
          payload={"model": "claude-plan:sonnet"})
    r.add(EventType.TOOL_CALL, "b1", parent=s.id,
          payload={"tool": "run_shell", "ok": False, "error": "exit 1"})
    r.memo("b1", "pl", "spec missing auth flow", parent=s.id)  # handoff (peers)
    r.add(EventType.SPAN_ENDED, "b1", parent=s.id,
          payload={"name": "agent_turn", "status": "error", "error_type": "KeyError",
                   "duration_ms": 1200})
    r.memo("b1", "ceo", "done-ish")  # report
    r.memo("system", "ceo", "Builder-1 failed this turn")
    s2 = r.add(EventType.SPAN_STARTED, "b2", payload={"name": "agent_turn"})
    r.add(EventType.LLM_CALL, "b2", parent=s2.id, tokens_in=10, tokens_out=5, cost_usd=0.5,
          payload={"model": "claude-plan:opus"})
    r.add(EventType.TEST_VERDICT, "tester", payload={"passed": False, "attempt": 1,
                                                       "failures": ["a", "b"]})
    r.add(EventType.RUN_FAILED, "system", payload={"status": "failed",
                                                     "reason": "tester_retries_exhausted"})
    return r


def test_tree_edges_spans_and_cost() -> None:
    t = build_trace(_company().events)
    (root,) = t["tree"]
    assert root["name"] == "CEO"
    assert [c["name"] for c in root["children"]] == ["Planner", "Builder-1", "Builder-2"]
    kinds = [(e["kind"], e["from_name"], e["to_name"]) for e in t["edges"]
             if e["kind"] != "manages"]
    assert kinds == [("delegate", "owner", "CEO"), ("delegate", "CEO", "Builder-1"),
                     ("handoff", "Builder-1", "Planner"), ("report", "Builder-1", "CEO"),
                     ("system", "system", "CEO")]
    handoff = next(e for e in t["edges"] if e["kind"] == "handoff")
    assert handoff["reason"] == "spec missing auth flow" and handoff["span_id"]
    assert sum(1 for e in t["edges"] if e["kind"] == "manages") == 3

    s1, s2 = t["spans"]
    assert s1["status"] == "error" and s1["duration_ms"] == 1200
    assert s1["event_count"] == 3 and s1["llm_calls"] == 1 and s1["cost_usd"] == 0.02
    assert s2["status"] == "unfinished"  # run ended while it was open

    cost = t["cost"]
    assert cost["total_usd"] == pytest.approx(0.52)
    assert [m["model"] for m in cost["by_model"]] == ["claude-plan:opus", "claude-plan:sonnet"]
    assert cost["by_agent"][0]["name"] == "Builder-2"
    s = t["summary"]
    assert s["status"] == "failed" and s["total_tokens"] == 165 and s["agents"] == 4
    assert s["edges"]["handoff"] == 1


def test_failures_first_failure_and_its_span_chain() -> None:
    t = build_trace(_company().events)
    kinds = [f["kind"] for f in t["failures"]]
    assert kinds == ["tool_error", "span_error", "span_unfinished", "test_failed",
                     "run_failed"]
    first = t["first_failure"]
    assert first["kind"] == "span_error" and first["agent_name"] == "Builder-1"
    assert [c["name"] for c in first["chain"]] == ["agent_turn"]
    assert "Builder-1" in format_trace(t)


def test_handoff_loop_is_detected() -> None:
    r = _company()
    for i in range(8):  # 4 round trips
        r.memo("b1", "b2", f"ping {i}") if i % 2 == 0 else r.memo("b2", "b1", f"pong {i}")
    t = build_trace(r.events)
    (loop,) = t["handoff_loops"]
    assert loop["round_trips"] == 4 and set(loop["names"]) == {"Builder-1", "Builder-2"}
    assert any(f["kind"] == "handoff_loop" for f in t["failures"])
    assert build_trace(r.events, loop_round_trips=4)["handoff_loops"] == []


def test_agent_activity_and_filters() -> None:
    events = _company().events
    act = agent_activity(events, "b1")
    cats = [(i["category"], i["direction"]) for i in act["items"]]
    assert ("memo", "in") in cats and ("llm", "out") in cats and ("span", "out") in cats
    assert any("spec missing auth flow" in i["text"] for i in act["items"])
    with pytest.raises(NotFound):
        agent_activity(events, "nobody")
    assert [str(e.type) for e in filter_events(events, agent="b2", types=["llm."])] == [
        "llm.call"]
    span_id = next(e.id for e in events if e.type == EventType.SPAN_STARTED)
    assert len(filter_events(events, span=span_id)) == 5
    with pytest.raises(NotFound):
        build_trace([])


# ---- a real (fake-LLM) run: spans in the log, CLI, HTTP, logs ----------------------------


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("AICORP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AICORP_MEETINGS", "")
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: False)
    return tmp_path / "home"


def _fake_run(capsys: pytest.CaptureFixture[str]) -> str:
    argv = ["run", V2_DEMO_GOAL, "--fake", "--demo", "shortener", "--yes",
            "--budget", str(FREEZE_DEMO_BUDGET_USD)]
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    return next(line.split(": ", 1)[1].strip() for line in out.splitlines()
                if line.startswith("run_id: "))


def test_a_run_is_one_trace(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_id = _fake_run(capsys)
    services = build_services(Settings.from_env(), llm=FakeLLM())
    events = services.store.events.query(run_id)
    started = [e for e in events if e.type == EventType.SPAN_STARTED]
    ended = {e.parent_event_id for e in events if e.type == EventType.SPAN_ENDED}
    names = {e.payload["name"] for e in started}
    assert {"ceo_plan", "agent_turn", "tester_run", "finish"} <= names
    assert {s.id for s in started} == ended  # every span closed
    # every agent llm.call ran inside a span
    llm = [e for e in events if e.type == EventType.LLM_CALL]
    assert llm and all(e.parent_event_id in ended for e in llm)
    ok, _bad, _why = __import__("aicorp.bus.hashchain", fromlist=["verify"]).verify(
        events, services.store.events.hashes(run_id))
    assert ok  # stamping happens before hashing

    t = build_trace(events)
    assert t["summary"]["status"] == "finished" and t["summary"]["spans"] == len(started)
    assert t["tree"] and t["tree"][0]["role"] == "ceo"
    assert t["first_failure"] is None

    assert cli.main(["trace", run_id]) == 0
    out = capsys.readouterr().out
    assert "WHO MANAGED WHOM" in out and "WHO HANDED OFF TO WHOM" in out and "SPANS" in out
    assert cli.main(["trace", run_id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["summary"]["trace_id"] == run_id
    ceo_name = t["tree"][0]["name"]
    assert cli.main(["trace", run_id, "--agent", ceo_name.lower()]) == 0
    assert f"activity of {ceo_name}" in capsys.readouterr().out
    assert cli.main(["trace", "nope"]) == 2

    from aicorp.api.app import create_app

    client = TestClient(create_app(Settings.from_env(), fake=True), base_url="http://127.0.0.1")
    assert client.get("/api/traces").json()[0]["trace_id"] == run_id
    assert client.get(f"/api/traces/{run_id}").json()["summary"]["status"] == "finished"
    assert client.get(f"/api/traces/{run_id}/tree").json()["tree"]
    assert "edges" in client.get(f"/api/traces/{run_id}/handoffs").json()
    assert len(client.get(f"/api/traces/{run_id}/spans").json()) == len(started)
    llm_only = client.get(f"/api/traces/{run_id}/events",
                          params={"type": "llm.call", "agent": ceo_name}).json()
    assert llm_only and {e["type"] for e in llm_only} == {"llm.call"}
    assert client.get(f"/api/traces/{run_id}/cost").json()["by_model"]
    assert client.get(f"/api/traces/{run_id}/failures").json()["first_failure"] is None
    ceo_id = t["tree"][0]["agent_id"]
    assert client.get(f"/api/agents/{ceo_id}/activity").json()["items"]
    assert client.get(f"/api/traces/{run_id}/agents/{ceo_name}/activity").json()["items"]
    assert client.get("/api/traces/nope").status_code == 404
    assert client.get("/api/agents/nope/activity").status_code == 404
    live = client.get(f"/api/traces/{run_id}/live", follow_redirects=False)
    assert live.status_code == 307 and live.headers["location"].endswith("/stream")


def test_json_log_lines_carry_trace_span_and_agent_ids() -> None:
    log = _log()
    fmt = cli.JsonLogFormatter()
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "hello", None, None)
    assert "span_id" not in json.loads(fmt.format(rec))
    with spans.work_span(log, "r9", "agent_turn", actor_id="a1") as span:
        span.agent_id = "a1"
        data = json.loads(fmt.format(rec))
    assert data["trace_id"] == data["run_id"] == "r9"
    assert data["span_id"] == span.id and data["agent_id"] == "a1"
