"""V1 end-to-end: the demo company on REAL components (SQLite store, governance, LangGraph
runtime, roles, tools, workspace) with the scripted demo LLM. Part D V1 demo + acceptance
checks.

These need every stream merged; with Phase 0 stubs they fail with NotImplementedError.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, BaseMessage

from aicorp import cli
from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL, build_demo_llm
from aicorp.models.budget import Usage
from aicorp.models.events import Event, EventType
from aicorp.models.org import AgentSpec
from aicorp.runtime.company import Company, RunReport
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.services import Services, build_services
from aicorp.tools.base import ROLE_TOOLS, TOOL_NAMES

ONE_CALL_USD = 0.002  # fake usage (1000 in / 500 out) at FAKE_MODEL prices
EPS = 1e-9


def _boot(settings: Settings, llm: FakeLLM | None = None) -> tuple[Services, Company, FakeLLM]:
    llm = llm or build_demo_llm()
    services = build_services(settings, llm=llm)
    return services, Company(services), llm


def _types(events: Sequence[Event]) -> list[EventType]:
    return [e.type for e in events]


def _index(events: Sequence[Event], type_: EventType) -> int:
    return next(i for i, e in enumerate(events) if e.type == type_)


@pytest.fixture
def passing_run(settings: Settings) -> tuple[Services, RunReport, RunReport]:
    services, company, _ = _boot(settings)
    started = company.start(DEMO_GOAL)
    finished = company.approve(started.run_id)
    return services, started, finished


# ---- the demo ---------------------------------------------------------------------


def test_demo_run_end_to_end(settings: Settings, passing_run) -> None:
    services, started, report = passing_run
    assert started.awaiting_approval and started.status == "awaiting_approval"
    assert started.proposal is not None
    assert [r.name for r in started.proposal.roles] == ["planner", "builder", "fixer"]

    assert report.status == "finished", report.failure_reason
    assert not report.awaiting_approval
    assert report.verdict is not None and report.verdict.passed
    assert report.verdict.exit_code == 0
    assert report.verdict.review_passed

    ws = Path(report.workspace)
    for name in ("todo.py", "test_todo.py", "SPEC.md"):
        assert (ws / name).is_file(), name
    assert "def main" in (ws / "todo.py").read_text(encoding="utf-8")

    assert 0 < report.spent_usd <= report.cap_usd
    assert report.cap_usd == pytest.approx(settings.limits.company_budget_usd)
    assert report.spent_usd == pytest.approx(services.store.run_spent(report.run_id))
    assert sum(report.spend_by_agent.values()) == pytest.approx(report.spent_usd)
    assert {"ceo", "planner", "builder", "tester"} <= set(report.spend_by_agent)


# ---- acceptance check: spend reaches the cap ---------------------------------------


class _OneBigCallLLM(FakeLLM):
    """Demo LLM whose first planner call bills BIG_USAGE instead of the usual $0.002."""

    def __init__(self, base: FakeLLM, big: Usage) -> None:
        super().__init__(base.scripts, usage=base.usage, model=base.model)
        self.big, self.used_big = big, False

    def call(self, agent, messages, tools):  # type: ignore[no-untyped-def]
        resp = super().call(agent, messages, tools)
        if agent.name == "planner" and not self.used_big:
            self.used_big = True
            return resp.model_copy(update={"usage": self.big})
        return resp


def test_cap_stops_run_with_failure(settings: Settings) -> None:
    """Agent budgets are carved from the cap, so with equal-cost calls an agent budget
    always trips first. One expensive planner call ($1.00 against a $1.00 cap) pushes the
    company over the cap; the next agent that still has budget must hit the company check."""
    big = Usage(tokens_in=1_000_000, tokens_out=0)  # $1.00 at FAKE_MODEL prices
    llm = _OneBigCallLLM(build_demo_llm(), big)
    services, company, _ = _boot(settings, llm)
    started = company.start(DEMO_GOAL)
    report = company.approve(started.run_id)
    cap = settings.limits.company_budget_usd

    assert llm.used_big
    assert report.status == "failed"
    assert report.failure_reason == "company_budget_exceeded"
    spent = services.store.run_spent(report.run_id)
    big_usd = services.ledger.cost_of(llm.model, big)
    assert cap < spent <= cap + big_usd + EPS  # overshoot of at most one call
    events = services.store.events.query(report.run_id)
    failed = [e for e in events if e.type == EventType.RUN_FAILED]
    assert failed and failed[-1].payload.get("reason") == "company_budget_exceeded"
    assert EventType.RUN_FINISHED not in _types(events)
    assert EventType.TEST_VERDICT not in _types(events)
    # Once cumulative spend reached the cap, nothing else was charged or called.
    total = 0.0
    for k, e in enumerate(events):
        if e.type == EventType.BUDGET_CHARGED:
            total += e.cost_usd
            if total >= cap:
                rest = _types(events[k + 1:])
                assert EventType.BUDGET_CHARGED not in rest and EventType.LLM_CALL not in rest
                break
    else:
        raise AssertionError("spend never reached the cap")


# ---- acceptance check: aicorp kill halts a live run within one LLM call ------------


def test_kill_mid_run_halts_within_one_call(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    """The builder's first LLM reply runs `aicorp kill <run_id>` through the CLI (its own
    store connection, like a separate process) and then asks for write_file."""
    monkeypatch.setenv("AICORP_HOME", str(settings.home))
    llm = build_demo_llm()
    original = llm.scripts["builder"][0]
    killed_at: list[int] = []

    def kill_then_reply(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
        assert cli.main(["kill", agent.run_id, "--reason", "e2e kill"]) == 0
        killed_at.append(len(llm.calls))
        assert isinstance(original, AIMessage)
        return original.model_copy(deep=True)

    llm.scripts["builder"][0] = kill_then_reply
    services, company, _ = _boot(settings, llm)
    started = company.start(DEMO_GOAL)
    report = company.approve(started.run_id)

    assert killed_at, "the kill item never ran"
    assert report.status == "halted"
    assert len(llm.calls) == killed_at[0]  # no LLM call STARTED after the kill

    events = services.store.events.query(report.run_id)
    k = _index(events, EventType.KILLSWITCH_ENGAGED)
    assert events[k].actor_id == "owner" and events[k].payload.get("reason") == "e2e kill"
    after = events[k + 1:]
    builder = services.store.get_agent_by_name(report.run_id, "builder")
    assert builder is not None
    # The in-flight call (the one that pressed kill) is the only llm.call logged afterwards.
    late_calls = [e for e in after if e.type == EventType.LLM_CALL]
    assert len(late_calls) <= 1 and all(e.actor_id == builder.id for e in late_calls)
    assert EventType.TOOL_CALL not in _types(after)
    assert EventType.ARTIFACT_WRITTEN not in _types(after)
    assert not (Path(report.workspace) / "todo.py").exists()
    failed = [e for e in after if e.type == EventType.RUN_FAILED]
    assert failed and failed[-1].payload.get("status") == "halted"


# ---- acceptance check: real exit codes, nobody can edit a verdict ------------------


def test_verdict_has_real_exit_code_and_no_tool_edits_it(passing_run) -> None:
    services, _, report = passing_run
    verdicts = services.store.events.query(report.run_id, types=[EventType.TEST_VERDICT])
    assert len(verdicts) == 1
    payload = verdicts[0].payload
    assert type(payload["exit_code"]) is int and payload["exit_code"] == 0
    assert payload["passed"] is True and payload["test_command"]
    assert "passed" in payload["output_tail"]  # real pytest output
    tester = services.store.get_agent_by_name(report.run_id, "tester")
    assert tester is not None and verdicts[0].actor_id == tester.id

    assert not any("event" in t or "verdict" in t for t in TOOL_NAMES)
    agents = services.store.list_agents(report.run_id)
    for agent in agents:
        assert set(agent.tools) <= set(TOOL_NAMES), agent.name
        assert set(agent.tools) <= set(ROLE_TOOLS[agent.role]), agent.name
        offered = {s.name for s in services.tools.specs_for(agent)}
        assert offered <= set(ROLE_TOOLS[agent.role]), agent.name
    ceo = next(a for a in agents if a.role == "ceo")
    assert set(ceo.tools) <= set(ROLE_TOOLS["ceo"])
    assert not {"write_file", "run_shell"} & set(ceo.tools)
    assert tester.protected and tester.parent_id is None and tester.reports_to == "owner"


def test_failing_build_gets_real_nonzero_exit_code(settings: Settings) -> None:
    llm = build_demo_llm()
    builder = llm.scripts["builder"]
    broken = "def test_broken():\n    assert 1 + 1 == 3\n"
    builder[1] = AIMessage(content="", tool_calls=[{
        "name": "write_file", "args": {"path": "test_todo.py", "content": broken}, "id": "call_broken"}])
    services, company, _ = _boot(settings, llm)
    started = company.start(DEMO_GOAL)
    report = company.approve(started.run_id)

    verdicts = services.store.events.query(report.run_id, types=[EventType.TEST_VERDICT])
    assert verdicts, "tester never ran"
    first = verdicts[0].payload
    assert type(first["exit_code"]) is int and first["exit_code"] == 1  # pytest: tests failed
    assert first["passed"] is False
    assert report.status != "finished"


# ---- acceptance check: every state change appears in events ------------------------


REQUIRED = [
    EventType.RUN_STARTED, EventType.ORG_PROPOSED, EventType.HUMAN_INTERRUPT,
    EventType.HUMAN_REPLY, EventType.ORG_APPROVED, EventType.AGENT_HIRED, EventType.MEMO_SENT,
    EventType.MEMO_READ, EventType.LLM_CALL, EventType.BUDGET_CHARGED, EventType.TOOL_CALL,
    EventType.ARTIFACT_WRITTEN, EventType.RUN_DONE_DECLARED, EventType.TEST_STARTED,
    EventType.TEST_VERDICT, EventType.RUN_FINISHED,
]


def test_every_state_change_is_an_event(passing_run) -> None:
    services, _, report = passing_run
    events = services.store.events.query(report.run_id)
    types = _types(events)
    missing = [t.value for t in REQUIRED if t not in types]
    assert not missing, missing

    hired = [e for e in events if e.type == EventType.AGENT_HIRED]
    assert sorted(e.payload["name"] for e in hired) == ["builder", "ceo", "fixer", "planner", "tester"]
    seqs = [e.seq for e in events]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert types[0] == EventType.RUN_STARTED

    order = [EventType.RUN_STARTED, EventType.ORG_PROPOSED, EventType.HUMAN_INTERRUPT,
             EventType.HUMAN_REPLY, EventType.ORG_APPROVED, EventType.RUN_DONE_DECLARED,
             EventType.TEST_STARTED, EventType.TEST_VERDICT, EventType.RUN_FINISHED]
    positions = [_index(events, t) for t in order]
    assert positions == sorted(positions), [t.value for t in order]

    # Every LLM call is charged, every write is an artifact, every memo read was sent.
    counts = Counter(types)
    assert counts[EventType.LLM_CALL] == counts[EventType.BUDGET_CHARGED]
    artifacts = {e.payload["path"] for e in events if e.type == EventType.ARTIFACT_WRITTEN}
    assert {"SPEC.md", "todo.py", "test_todo.py"} <= artifacts
    assert counts[EventType.MEMO_READ] <= counts[EventType.MEMO_SENT]
    assert sum(e.cost_usd for e in events if e.type == EventType.BUDGET_CHARGED) == pytest.approx(
        report.spent_usd)


# ---- the CLI demo ------------------------------------------------------------------


RUN_ID = re.compile(r"run_id: (\S+)")


def test_cli_run_yes_fake_then_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                      capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("AICORP_HOME", str(tmp_path / "home"))
    assert cli.main(["run", DEMO_GOAL, "--yes", "--fake"]) == 0
    out = capsys.readouterr().out
    match = RUN_ID.search(out)
    assert match, out
    run_id = match.group(1)
    assert "Verdict: PASSED (exit code 0" in out
    assert "Status: finished" in out and "Cost report" in out and "Workspace:" in out

    assert cli.main(["events", run_id]) == 0
    lines = capsys.readouterr().out.splitlines()
    text = "\n".join(lines)
    for t in ("run.started", "org.approved", "agent.hired", "llm.call", "test.verdict", "run.finished"):
        assert t in text, t
    assert any("builder" in line and "artifact.written" in line for line in lines)

    assert cli.main(["events", run_id, "--json", "--type", "test.verdict"]) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(rows) == 1 and rows[0]["payload"]["exit_code"] == 0


def test_cli_run_then_approve_in_fresh_company(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    """`aicorp run` without a TTY stops at the gate; `aicorp approve --fake` resumes it from
    the checkpoint with brand-new services (as a second process would)."""
    monkeypatch.setenv("AICORP_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: False)
    assert cli.main(["run", DEMO_GOAL, "--fake"]) == 0
    out = capsys.readouterr().out
    run_id = RUN_ID.search(out).group(1)  # type: ignore[union-attr]
    assert f"aicorp approve {run_id} --fake" in out

    assert cli.main(["approve", run_id, "--fake"]) == 0
    assert "Verdict: PASSED" in capsys.readouterr().out
    assert cli.main(["approve", run_id, "--fake"]) == 2  # no longer awaiting approval
