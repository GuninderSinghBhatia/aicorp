"""V5 S3 observability: OpenTelemetry tracing, event-log metrics, alerts, HTTP routes,
`aicorp metrics` and the dashboard. Fake LLM only."""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from aicorp import cli
from aicorp.config import FAKE_MODEL, Settings
from aicorp.demo import FREEZE_DEMO_BUDGET_USD, V2_DEMO_GOAL
from aicorp.errors import NotFound
from aicorp.models.events import Event, EventType
from aicorp.models.org import SYSTEM, AgentSpec
from aicorp.models.run import Run
from aicorp.observability import metrics, tracing
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.runtime.llm import governed_call
from aicorp.services import build_services

UI_DASHBOARD = Path(__file__).resolve().parents[1] / "src" / "aicorp" / "ui" / "dashboard"


@pytest.fixture(autouse=True)
def _tracing_off() -> Iterator[None]:
    tracing.reset()
    yield
    tracing.reset()


@pytest.fixture
def exporter() -> InMemorySpanExporter:
    exp = InMemorySpanExporter()
    tracing.install_exporter(exp)
    return exp


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("AICORP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AICORP_MEETINGS", "")
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: False)
    return tmp_path / "home"


def _run_id(out: str) -> str:
    return next(line.split(": ", 1)[1].strip() for line in out.splitlines()
                if line.startswith("run_id: "))


def _fake_run(capsys: pytest.CaptureFixture[str]) -> str:
    argv = ["run", V2_DEMO_GOAL, "--fake", "--demo", "shortener", "--yes",
            "--budget", str(FREEZE_DEMO_BUDGET_USD)]
    code = cli.main(argv)
    out = capsys.readouterr().out
    if code != 0:  # DEBUG
        svc = build_services(Settings.from_env(), llm=FakeLLM())
        for e in svc.store.events.query(_run_id(out), types=[EventType.TEST_VERDICT]):
            print("TAIL", e.payload.get("output_tail"))
    assert code == 0
    assert "Verdict: PASSED" in out
    return _run_id(out)


def _services(home: Path) -> Any:
    return build_services(Settings.from_env(), llm=FakeLLM())


# ---- tracing basics --------------------------------------------------------------------


def test_trace_id_is_deterministic_per_run() -> None:
    assert tracing.trace_id_for("r1") == tracing.trace_id_for("r1")
    assert tracing.trace_id_for("r1") != tracing.trace_id_for("r2")
    assert len(tracing.trace_id_hex("r1")) == 32
    assert 0 < tracing.root_span_id_for("r1") < 2 ** 64


def test_tracing_off_is_a_noop_and_never_raises() -> None:
    assert not tracing.enabled()
    with tracing.span("agent_turn", run_id="r", agent_id="a"):
        pass
    # The caller's exception passes through untouched.
    with pytest.raises(ValueError), tracing.span("llm.call", run_id="r"):
        raise ValueError("boom")
    # A broken services object must not leak out of the hook.
    tracing.after_llm_call(object(), object(), model="m", tokens_in=1,  # type: ignore[arg-type]
                           tokens_out=1, cost_usd=0.1)


def test_setup_modes(settings: Settings, caplog: pytest.LogCaptureFixture) -> None:
    tracing.setup(settings.model_copy(update={"otel_exporter": "console"}))
    assert tracing.enabled()
    tracing.setup(settings)  # "none"
    assert not tracing.enabled()
    with caplog.at_level(logging.WARNING, logger="aicorp.observability.tracing"):
        tracing._warned.discard("otlp-missing")
        tracing.setup(settings.model_copy(update={"otel_exporter": "otlp"}))
    try:
        import opentelemetry.exporter.otlp  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        assert not tracing.enabled()  # falls back to none, logged once
        assert any("opentelemetry-exporter-otlp" in r.getMessage() for r in caplog.records)
    tracing.setup(settings.model_copy(update={"otel_exporter": "bogus"}))
    assert not tracing.enabled()


def test_console_exporter_writes_spans_to_stderr(
        settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    tracing.setup(settings.model_copy(update={"otel_exporter": "console"}))
    with tracing.span("agent_turn", run_id="run-x", agent_id="a1"):
        pass
    tracing.force_flush()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert tracing.trace_id_hex("run-x") in captured.err
    assert "agent_turn" in captured.err


def test_spans_nest_and_share_the_run_trace(exporter: InMemorySpanExporter) -> None:
    with (tracing.span("agent_turn", run_id="r1", agent_id="a"),
          tracing.span("llm.call", run_id="r1", agent_id="a", model="m")):
        pass
    with tracing.span("llm.call", run_id="r2", agent_id="b", model="m"):
        pass
    spans = {s.name + s.attributes["aicorp.run_id"]: s for s in exporter.get_finished_spans()}
    turn, call, other = spans["agent_turnr1"], spans["llm.callr1"], spans["llm.callr2"]
    assert turn.context.trace_id == call.context.trace_id == tracing.trace_id_for("r1")
    assert call.parent.span_id == turn.context.span_id
    assert turn.parent.span_id == tracing.root_span_id_for("r1")
    assert other.context.trace_id == tracing.trace_id_for("r2")


def test_span_records_errors(exporter: InMemorySpanExporter) -> None:
    with pytest.raises(RuntimeError), tracing.span("agent_turn", run_id="r1"):
        raise RuntimeError("x")
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code.name == "ERROR"
    assert span.attributes["aicorp.outcome"] == "RuntimeError"


# ---- the acceptance checks on a whole fake run -------------------------------------------


def test_full_run_trace_covers_every_turn_and_llm_call(
        home: Path, capsys: pytest.CaptureFixture[str], exporter: InMemorySpanExporter) -> None:
    run_id = _fake_run(capsys)
    services = _services(home)
    events = services.store.events.query(run_id)
    tracing.on_run_end(services, run_id, status="finished")  # the Lead wires this (CR)

    spans = [s for s in exporter.get_finished_spans()
             if s.context.trace_id == tracing.trace_id_for(run_id)]
    assert spans, "no spans for the run"
    by_name = Counter(s.name for s in spans)
    root = next(s for s in spans if s.name == "run")
    assert by_name["run"] == 1 and root.context.span_id == tracing.root_span_id_for(run_id)
    assert root.parent is None

    # Every LLM call in the event log has exactly one llm.call span with its tokens/cost.
    llm_events = [e for e in events if e.type == EventType.LLM_CALL]
    llm_spans = [s for s in spans if s.name == "llm.call"]
    assert len(llm_spans) == len(llm_events) > 0
    span_usage = Counter((s.attributes["aicorp.agent_id"], s.attributes["aicorp.tokens_in"],
                          s.attributes["aicorp.tokens_out"],
                          round(s.attributes["aicorp.cost_usd"], 9)) for s in llm_spans)
    event_usage = Counter((e.actor_id, e.tokens_in, e.tokens_out, round(e.cost_usd, 9))
                          for e in llm_events)
    assert span_usage == event_usage
    assert all(s.attributes["aicorp.run_id"] == run_id and s.attributes["aicorp.model"]
               for s in llm_spans)

    # Agent turns: one span per turn, each tagged with the agent; every agent that took a
    # turn in the log has turn spans, and LLM calls made inside a turn nest under it.
    turns = [s for s in spans if s.name == "agent_turn"]
    assert turns
    hired = {e.target_id for e in events if e.type == EventType.AGENT_HIRED}
    assert {s.attributes["aicorp.agent_id"] for s in turns} <= hired
    turn_ids = {s.context.span_id for s in turns}
    nested = [s for s in llm_spans if s.parent.span_id in turn_ids]
    assert nested
    for s in nested:
        parent = next(t for t in turns if t.context.span_id == s.parent.span_id)
        assert parent.attributes["aicorp.agent_id"] == s.attributes["aicorp.agent_id"]

    # End to end: every span chains up to the run's root span.
    ids = {s.context.span_id: s for s in spans}
    for s in spans:
        node = s
        while node.parent is not None:
            node = ids[node.parent.span_id]
        assert node is root


def test_spend_per_agent_matches_the_ledger(
        home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_id = _fake_run(capsys)
    store = _services(home).store
    m = metrics.metrics_for_run(store, run_id)
    ledger = store.spend_by_agent(run_id)
    assert ledger and sum(ledger.values()) > 0
    ours = {a["agent_id"]: a["usd"] for a in m["agents"] if a["usd"]}
    assert set(ours) == set(ledger)
    for aid, usd in ledger.items():
        assert ours[aid] == pytest.approx(usd, abs=1e-9)
    assert m["totals"]["usd"] == pytest.approx(store.run_spent(run_id), abs=1e-9)
    assert sum(t["usd"] for t in m["teams"]) == pytest.approx(m["totals"]["usd"], abs=1e-9)
    # Tokens per agent equal the ledger's tokens too (budget.charged mirrors each entry).
    assert m["totals"]["tokens_in"] == sum(e.tokens_in for e in store.events.query(
        run_id, types=[EventType.BUDGET_CHARGED]))
    assert m["run"]["status"] == "finished" and m["run"]["succeeded"] is True
    assert m["counts"]["hires"] >= 4 and m["verdict"]["passed"] is True
    assert m["counts"]["tester_retries"] == max(m["counts"]["tester_attempts"] - 1, 0)


# ---- alerts ------------------------------------------------------------------------------


def _agent(services: Any, run_id: str) -> AgentSpec:
    spec = AgentSpec(run_id=run_id, name="builder", role="builder", team="engineering",
                     parent_id=None, reports_to="owner", system_prompt="x", tools=[],
                     model=FAKE_MODEL, budget_usd=1.0, depth=1)
    return services.store.add_agent(spec, actor_id=SYSTEM)


def test_spend_alert_is_raised_once_per_run(settings: Settings) -> None:
    settings.spend_alert_fraction = 0.005  # one fake call costs $0.002 of a $1 cap
    services = build_services(settings, llm=FakeLLM())
    run = services.store.create_run(Run(goal="g", company_budget_usd=1.0))
    agent = _agent(services, run.id)
    msgs = [HumanMessage(content="hi")]
    governed_call(services, agent, msgs, [])
    alerts = services.store.events.query(run.id, types=[EventType.ALERT_RAISED])
    assert alerts == []  # $0.002 < $0.005
    for _ in range(4):
        governed_call(services, agent, msgs, [])
    alerts = services.store.events.query(run.id, types=[EventType.ALERT_RAISED])
    assert len(alerts) == 1
    p = alerts[0].payload
    assert p["kind"] == "spend" and p["cap_usd"] == 1.0 and p["spent_usd"] >= 0.005
    assert alerts[0].actor_id == SYSTEM
    # A second process (fresh in-memory state) does not alert again: the log is the truth.
    tracing.reset()
    governed_call(services, agent, msgs, [])
    assert len(services.store.events.query(run.id, types=[EventType.ALERT_RAISED])) == 1
    m = metrics.metrics_for_run(services.store, run.id)
    assert [a["kind"] for a in m["alerts"]] == ["spend"]


def test_no_spend_alert_below_threshold(settings: Settings) -> None:
    services = build_services(settings, llm=FakeLLM())
    run = services.store.create_run(Run(goal="g", company_budget_usd=1.0))
    agent = _agent(services, run.id)
    governed_call(services, agent, [HumanMessage(content="hi")], [])
    assert services.store.events.query(run.id, types=[EventType.ALERT_RAISED]) == []


def test_failed_run_alert(settings: Settings, caplog: pytest.LogCaptureFixture) -> None:
    services = build_services(settings, llm=FakeLLM())
    run = services.store.create_run(Run(goal="g", company_budget_usd=1.0))
    services.store.set_run_status(run.id, "failed", actor_id=SYSTEM, reason="stalled")
    # Before the run-end hook is wired, metrics derive the failure alert from run.failed.
    m = metrics.metrics_for_run(services.store, run.id)
    assert [(a["kind"], a["derived"]) for a in m["alerts"]] == [("run_failed", True)]
    with caplog.at_level(logging.WARNING, logger="aicorp.observability.tracing"):
        tracing.on_run_end(services, run.id, status="failed", reason="stalled")
        tracing.on_run_end(services, run.id, status="failed", reason="stalled")
    alerts = services.store.events.query(run.id, types=[EventType.ALERT_RAISED])
    assert len(alerts) == 1 and alerts[0].payload["reason"] == "stalled"
    m = metrics.metrics_for_run(services.store, run.id)
    assert [(a["kind"], a["derived"]) for a in m["alerts"]] == [("run_failed", False)]
    # The tracing log line carries the run id (structured logs, Part C 2.14).
    rec = next(r for r in caplog.records if "alert" in r.getMessage())
    assert rec.run_id == run.id
    # A finished run raises no alert.
    ok = services.store.create_run(Run(goal="g2", company_budget_usd=1.0))
    tracing.on_run_end(services, ok.id, status="finished")
    assert services.store.events.query(ok.id, types=[EventType.ALERT_RAISED]) == []


# ---- metrics folding (synthetic logs) ----------------------------------------------------


def _ev(seq: int, run_id: str, type_: EventType, actor: str = SYSTEM, target: str | None = None,
        **payload: Any) -> Event:
    return Event(seq=seq, company_id=run_id, run_id=run_id, type=type_, actor_id=actor,
                 target_id=target, payload=payload)


def _synthetic(run_id: str, *, end: str) -> list[Event]:
    evs = [
        _ev(1, run_id, EventType.RUN_STARTED, "owner", goal="build", template="t", budget_usd=1.0),
        _ev(2, run_id, EventType.AGENT_HIRED, SYSTEM, "ceo", name="ceo", role="ceo",
            team="leadership", budget_usd=0.3),
        _ev(3, run_id, EventType.AGENT_HIRED, "ceo", "b", name="builder", role="builder",
            team="engineering", budget_usd=0.3),
        _ev(4, run_id, EventType.AGENT_HIRED, "b", "i", name="intern", role="builder",
            team="engineering", budget_usd=0.1),
        _ev(5, run_id, EventType.LLM_CALL, "b", model="m", retries=2),
        _ev(6, run_id, EventType.BUDGET_CHARGED, "b", usd=0.25, tokens_in=10, tokens_out=5),
        _ev(7, run_id, EventType.LLM_CALL, "ceo", model="m", error="TimeoutError"),
        _ev(8, run_id, EventType.LLM_FALLBACK, "ceo", from_model="m", to_model="f"),
        _ev(9, run_id, EventType.LLM_CALL, "ceo", model="f", cached=True),
        _ev(10, run_id, EventType.BUDGET_CHARGED, "ceo", usd=0.5, tokens_in=7, tokens_out=3),
        _ev(11, run_id, EventType.AGENT_RETIRED, "hr", "i", reason="idle"),
        _ev(12, run_id, EventType.TEST_STARTED, "tester", attempt=1),
        _ev(13, run_id, EventType.TEST_VERDICT, "tester", passed=False, attempt=1),
        _ev(14, run_id, EventType.TEST_STARTED, "tester", attempt=2),
        _ev(15, run_id, EventType.TEST_VERDICT, "tester", passed=end == "finished", attempt=2),
    ]
    if end == "finished":
        evs.append(_ev(16, run_id, EventType.RUN_FINISHED))
    elif end in ("failed", "halted"):
        evs.append(_ev(16, run_id, EventType.RUN_FAILED, status=end, reason="why"))
    return evs


def test_run_metrics_fold() -> None:
    m = metrics.run_metrics(_synthetic("r1", end="finished"))
    t = m["totals"]
    assert t["usd"] == pytest.approx(0.75) and t["tokens_in"] == 17 and t["tokens_out"] == 8
    assert (t["llm_calls"], t["llm_errors"], t["llm_retries"], t["fallbacks"],
            t["cached_calls"]) == (3, 1, 2, 1, 1)
    agents = {a["name"]: a for a in m["agents"]}
    assert agents["builder"]["usd"] == pytest.approx(0.25)
    assert agents["ceo"]["llm_errors"] == 1 and agents["ceo"]["fallbacks"] == 1
    assert agents["intern"]["status"] == "retired" and agents["intern"]["usd"] == 0
    teams = {tm["team"]: tm for tm in m["teams"]}
    assert teams["engineering"]["agents"] == 2
    assert teams["leadership"]["usd"] == pytest.approx(0.5)
    c = m["counts"]
    assert (c["hires"], c["hires_by_agents"], c["retirements"]) == (3, 2, 1)
    assert (c["tester_attempts"], c["tester_retries"]) == (2, 1)
    assert m["run"]["spent_fraction"] == pytest.approx(0.75)
    assert m["alerts"] == [] and m["verdict"]["passed"] is True


def test_overall_metrics_success_rate() -> None:
    evs = (_synthetic("a", end="finished") + _synthetic("b", end="failed")
           + _synthetic("c", end="halted") + _synthetic("d", end="running"))
    m = metrics.overall_metrics(evs)
    assert m["runs"] == 4 and m["ended"] == 3 and m["succeeded"] == 1
    assert m["success_rate"] == pytest.approx(1 / 3)
    assert m["status_counts"]["halted"] == 1 and m["status_counts"]["planning"] == 1
    assert m["totals"]["usd"] == pytest.approx(3.0)
    assert m["counts"]["alerts"] == 2  # derived run_failed for b and c
    assert m["counts"]["tester_retries"] == 4
    assert metrics.overall_metrics([])["success_rate"] is None
    with pytest.raises(NotFound):
        metrics.run_metrics([])


# ---- CLI, HTTP and dashboard -------------------------------------------------------------


def test_cli_metrics(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_id = _fake_run(capsys)
    assert cli.main(["metrics", run_id]) == 0
    out = capsys.readouterr().out
    assert "per agent:" in out and "per team:" in out and run_id in out
    assert cli.main(["metrics", run_id, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["run"]["run_id"] == run_id and data["agents"]
    assert cli.main(["metrics"]) == 0
    assert "success rate 100%" in capsys.readouterr().out
    assert cli.main(["metrics", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["runs"] == 1
    assert cli.main(["metrics", "nope"]) == 2


def test_http_metrics_routes_and_dashboard(settings: Settings) -> None:
    from aicorp.api.app import create_app

    services = build_services(settings, llm=FakeLLM())
    run = services.store.create_run(Run(goal="g", company_budget_usd=1.0))
    agent = _agent(services, run.id)
    governed_call(services, agent, [HumanMessage(content="hi")], [])
    client = TestClient(create_app(settings, fake=True), base_url="http://127.0.0.1")
    r = client.get(f"/api/runs/{run.id}/metrics")
    assert r.status_code == 200
    body = r.json()
    assert body["agents"][0]["name"] == "builder"
    assert body["agents"][0]["usd"] == pytest.approx(services.store.agent_spent(agent.id))
    assert client.get("/api/runs/unknown/metrics").status_code == 404
    overall = client.get("/api/metrics").json()
    assert overall["runs"] == 1 and overall["recent"][0]["run_id"] == run.id
    page = client.get("/dashboard/")
    assert page.status_code == 200 and 'href="/"' in page.text
    assert 'href="/styles.css"' in page.text and "dashboard.js" in page.text
    assert client.get("/dashboard/dashboard.js").status_code == 200
    assert client.get("/dashboard/dashboard.css").status_code == 200


def test_dashboard_reads_only_metrics_routes_and_uses_tokens_with_fallbacks() -> None:
    js = (UI_DASHBOARD / "dashboard.js").read_text(encoding="utf-8")
    assert "/api/metrics" in js and "/metrics\"" in js
    assert "innerHTML" not in js  # all text goes in through textContent
    css = (UI_DASHBOARD / "dashboard.css").read_text(encoding="utf-8")
    import re

    uses = re.findall(r"var\(--[a-z-]+([^)]*)\)", css)
    assert uses and all(u.startswith(",") for u in uses)  # every token has a fallback
