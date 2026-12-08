"""CLI unit tests with a fake Company and in-memory services (no other stream needed)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aicorp import cli
from aicorp.config import FAKE_MODEL
from aicorp.errors import NotFound
from aicorp.models.events import EventType
from aicorp.models.org import AgentSpec, OrgProposal, RoleProposal
from aicorp.models.run import Run, Verdict
from aicorp.runtime.company import RunReport
from tests.fakes import InMemoryStore, MemKillSwitch

GOAL = "Build a CLI todo app in Python with add, list, done"


def _proposal() -> OrgProposal:
    return OrgProposal(
        roles=[
            RoleProposal(name="planner", role="planner", system_prompt="p",
                         tools=["send_memo", "write_file"], budget_usd=0.15),
            RoleProposal(name="builder", role="builder", system_prompt="b",
                         tools=["write_file", "run_tests"], budget_usd=0.2),
        ],
        spec="A todo app with add, list and done.",
        acceptance_criteria=["add works", "list works", "done works"],
    )


def _report(run_id: str = "R1", **kw: Any) -> RunReport:
    base: dict[str, Any] = dict(
        run_id=run_id, goal=GOAL, status="awaiting_approval", awaiting_approval=True,
        proposal=_proposal(), spent_usd=0.002, cap_usd=2.0,
        spend_by_agent={"ceo": 0.002}, workspace="/tmp/ws/R1",
    )
    base.update(kw)
    return RunReport(**base)


def _finished(run_id: str = "R1", **kw: Any) -> RunReport:
    verdict = Verdict(passed=True, exit_code=0, test_command="python -m pytest -q",
                      output_tail="7 passed", review_passed=True, attempt=1)
    base: dict[str, Any] = dict(
        status="finished", awaiting_approval=False, verdict=verdict, spent_usd=0.03,
        spend_by_agent={"ceo": 0.01, "builder": 0.012, "planner": 0.006, "tester": 0.002},
    )
    base.update(kw)
    return _report(run_id, **base)


class FakeCompany:
    """Records calls; behaviour is set per test through class attributes."""

    instances: list["FakeCompany"] = []
    start_report: RunReport = _report()
    approve_report: RunReport = _finished()
    current_report: RunReport = _report()

    def __init__(self, services: Any) -> None:
        self.services = services
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        FakeCompany.instances.append(self)

    def start(self, goal: str, **kw: Any) -> RunReport:
        self.calls.append(("start", (goal,), kw))
        return self.start_report

    def approve(self, run_id: str, **kw: Any) -> RunReport:
        self.calls.append(("approve", (run_id,), kw))
        return self.approve_report

    def report(self, run_id: str) -> RunReport:
        self.calls.append(("report", (run_id,), {}))
        if run_id == "missing":
            raise NotFound(run_id)
        return self.current_report


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """Patch Company and build_services; return the shared in-memory store and what
    build_services was called with."""
    monkeypatch.setenv("AICORP_HOME", str(tmp_path / "home"))
    # Real-model runs now need a Claude credential up front; build_services is faked here,
    # so this dummy key is never sent anywhere.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-" + "t" * 40)
    store = InMemoryStore()
    seen: dict[str, Any] = {}

    def fake_build_services(settings: Any, llm: Any = None) -> Any:
        seen["settings"], seen["llm"] = settings, llm
        return SimpleNamespace(settings=settings, store=store, killswitch=MemKillSwitch(store), llm=llm)

    FakeCompany.instances = []
    FakeCompany.start_report = _report()
    FakeCompany.approve_report = _finished()
    FakeCompany.current_report = _report()
    monkeypatch.setattr(cli, "build_services", fake_build_services)
    monkeypatch.setattr(cli, "Company", FakeCompany)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: False)
    return SimpleNamespace(store=store, seen=seen)


# ---- parsing --------------------------------------------------------------------


def test_parser_flags() -> None:
    a = cli.build_parser().parse_args(["run", GOAL, "--budget", "1.5", "--yes", "--fake"])
    assert (a.command, a.goal, a.budget, a.yes, a.fake) == ("run", GOAL, 1.5, True, True)
    a = cli.build_parser().parse_args(["events", "R1", "--type", "llm.call", "--type", "tool.call", "--json"])
    assert a.type == ["llm.call", "tool.call"] and a.json and not a.follow


def test_usage_errors_return_2(env: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([]) == 2
    assert cli.main(["fly", "x"]) == 2
    assert cli.main(["run", GOAL, "--budget", "abc"]) == 2
    assert cli.main(["run", GOAL, "--budget", "0"]) == 2
    assert cli.main(["events", "R1", "--type", "not.a.type"]) == 2
    assert "Known types" in capsys.readouterr().err
    assert FakeCompany.instances == []  # nothing ran


# ---- run ------------------------------------------------------------------------


def test_run_yes_prints_chart_verdict_and_cost(env: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["run", GOAL, "--yes", "--budget", "1.25"]) == 0
    out = capsys.readouterr().out
    company = FakeCompany.instances[0]
    assert company.calls[0] == ("start", (GOAL,), {"budget_usd": 1.25, "template": "code_company",
                                                  "folder": None})
    assert company.calls[1] == ("approve", ("R1",), {"approved": True, "note": ""})
    assert "run_id: R1" in out
    assert "planner" in out and "$0.1500" in out and "send_memo, write_file" in out
    assert "A todo app with add, list and done." in out
    assert "  1. add works" in out
    assert "Verdict: PASSED (exit code 0" in out and "failures: none" in out
    assert "Status: finished" in out
    assert "builder  $0.0120" in out
    assert "total    $0.0300 of $2.0000 cap (1.5%)" in out
    assert "Workspace: /tmp/ws/R1" in out
    assert env.seen["llm"] is None  # real provider path when --fake is absent


def test_run_fake_uses_demo_llm_and_fake_models(env: SimpleNamespace) -> None:
    assert cli.main(["run", GOAL, "--yes", "--fake"]) == 0
    llm, settings = env.seen["llm"], env.seen["settings"]
    assert type(llm).__name__ == "FakeLLM"
    assert llm.scripts["ceo"][0].tool_calls[0]["name"] == "propose_org"
    assert set(settings.role_models.values()) == {FAKE_MODEL}


def test_run_fake_demo_flag_picks_the_scripted_company(env: SimpleNamespace,
                                                       capsys: pytest.CaptureFixture[str]) -> None:
    a = cli.build_parser().parse_args(["run", GOAL])
    assert a.demo == "todo"
    assert cli.main(["run", GOAL, "--demo", "nope"]) == 2
    assert cli.main(["run", GOAL, "--yes", "--fake", "--demo", "shortener"]) == 0
    llm = env.seen["llm"]
    assert type(llm).__name__ == "V2DemoLLM" and "planner" in llm.scripts
    assert llm.scripts["ceo"][0].tool_calls[0]["name"] == "propose_org"
    # without a TTY the printed approve command keeps the demo
    assert cli.main(["run", GOAL, "--fake", "--demo", "shortener"]) == 0
    assert "aicorp approve R1 --fake --demo shortener" in capsys.readouterr().out
    # the fresh-process approve builds the same demo, minus propose_org
    assert cli.main(["approve", "R1", "--fake", "--demo", "shortener"]) == 0
    llm = env.seen["llm"]
    assert type(llm).__name__ == "V2DemoLLM"
    assert not any(getattr(i, "tool_calls", None) for i in llm.scripts["ceo"])
    # --demo without --fake changes nothing: the real provider path
    assert cli.main(["run", GOAL, "--yes", "--demo", "shortener"]) == 0
    assert env.seen["llm"] is None


def test_run_without_tty_prints_approve_command(env: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["run", GOAL, "--fake"]) == 0
    out = capsys.readouterr().out
    assert "aicorp approve R1 --fake" in out
    assert [c[0] for c in FakeCompany.instances[0].calls] == ["start"]


def test_run_tty_prompt_yes_and_no(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert cli.main(["run", GOAL]) == 0
    assert FakeCompany.instances[-1].calls[1][2]["approved"] is True

    FakeCompany.approve_report = _report(status="failed", awaiting_approval=False,
                                         failure_reason="rejected_by_owner")
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    assert cli.main(["run", GOAL]) == 1
    assert FakeCompany.instances[-1].calls[1][2]["approved"] is False


def test_run_failed_and_halted_exit_1(env: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    verdict = Verdict(passed=False, exit_code=2, test_command="pytest", output_tail="E",
                      review_passed=False, failures=["list prints nothing"], attempt=3)
    FakeCompany.approve_report = _finished(status="failed", verdict=verdict,
                                           failure_reason="tester_retries_exhausted")
    assert cli.main(["run", GOAL, "--yes"]) == 1
    out = capsys.readouterr().out
    assert "Verdict: FAILED (exit code 2" in out and "- list prints nothing" in out
    assert "Status: failed (tester_retries_exhausted)" in out

    FakeCompany.approve_report = _finished(status="halted", verdict=None, failure_reason="killswitch")
    assert cli.main(["run", GOAL, "--yes"]) == 1
    assert "Verdict: none" in capsys.readouterr().out


def test_run_ending_before_gate(env: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    FakeCompany.start_report = _report(status="halted", awaiting_approval=False, proposal=None,
                                       failure_reason="killswitch")
    assert cli.main(["run", GOAL, "--yes"]) == 1
    out = capsys.readouterr().out
    assert "Status: halted (killswitch)" in out
    assert "ended before the org chart reached the approval gate" in out
    assert [c[0] for c in FakeCompany.instances[0].calls] == ["start"]


def test_run_small_job_approved_automatically(env: SimpleNamespace,
                                              capsys: pytest.CaptureFixture[str]) -> None:
    # A small job's org chart is approved by the system (auto_approve_small) and the run
    # finishes inside start(): say so, and show the team, not "ended before the gate".
    FakeCompany.start_report = _finished()
    assert cli.main(["run", GOAL, "--yes"]) == 0
    out = capsys.readouterr().out
    assert "approval gate" not in out
    assert "approved automatically" in out
    assert "planner" in out and "A todo app with add, list and done." in out
    assert "Verdict: PASSED" in out
    assert [c[0] for c in FakeCompany.instances[0].calls] == ["start"]


# ---- approve --------------------------------------------------------------------


def test_approve_and_reject(env: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["approve", "R1", "--fake", "--note", "go"]) == 0
    company = FakeCompany.instances[-1]
    assert company.calls[-1] == ("approve", ("R1",), {"approved": True, "note": "go"})
    # fresh process: planning already happened, so the scripted CEO skips propose_org
    first = env.seen["llm"].scripts["ceo"][0]
    assert first.tool_calls[0]["name"] == "send_memo"

    FakeCompany.approve_report = _report(status="failed", awaiting_approval=False,
                                         failure_reason="rejected_by_owner")
    assert cli.main(["approve", "R1", "--reject"]) == 1
    assert FakeCompany.instances[-1].calls[-1][2]["approved"] is False
    assert "Rejected." in capsys.readouterr().out


def test_approve_not_awaiting_or_unknown(env: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    FakeCompany.current_report = _finished()
    assert cli.main(["approve", "R1"]) == 2
    assert "not awaiting approval" in capsys.readouterr().err
    assert cli.main(["approve", "missing"]) == 2


# ---- kill -----------------------------------------------------------------------


def _seed(store: InMemoryStore, status: str = "running") -> Run:
    run = store.create_run(Run(goal=GOAL, company_budget_usd=2.0))
    store.runs[run.id] = run.model_copy(update={"status": status})
    return run


def test_kill_engages_switch(env: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    run = _seed(env.store)
    assert cli.main(["kill", run.id, "--reason", "too slow"]) == 0
    assert env.store.is_killed(run.id)
    ev = env.store.events.query(run.id, types=[EventType.KILLSWITCH_ENGAGED])
    assert len(ev) == 1 and ev[0].actor_id == "owner" and ev[0].payload["reason"] == "too slow"
    assert "Kill switch engaged" in capsys.readouterr().out
    assert type(env.seen["llm"]).__name__ == "FakeLLM"  # never builds a provider client


def test_kill_finished_run_or_unknown(env: SimpleNamespace) -> None:
    run = _seed(env.store, status="finished")
    assert cli.main(["kill", run.id]) == 0
    assert not env.store.is_killed(run.id)
    assert cli.main(["kill", "nope"]) == 2


# ---- events ---------------------------------------------------------------------


def _agent(run_id: str, name: str) -> AgentSpec:
    return AgentSpec(run_id=run_id, name=name, role=name, team="eng", parent_id=None,
                     reports_to="owner", system_prompt="x", tools=["send_memo"],
                     model=FAKE_MODEL, budget_usd=0.1, depth=0)


def _seed_events(store: InMemoryStore) -> tuple[Run, AgentSpec, AgentSpec]:
    run = _seed(store)
    ceo = store.add_agent(_agent(run.id, "ceo"), actor_id="system")
    builder = store.add_agent(_agent(run.id, "builder"), actor_id="system")
    store.events.emit(run.id, EventType.LLM_CALL, ceo.id,
                      payload={"model": FAKE_MODEL, "tool_calls": ["send_memo"],
                               "api_key": "sk-ant-abcdefghijklmnop", "text": "x" * 300})
    store.events.emit(run.id, EventType.MEMO_SENT, ceo.id, target_id=builder.id,
                      payload={"kind": "task", "subject": "build it"})
    return run, ceo, builder


def test_events_lines_use_agent_names_and_redact(env: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    run, _, _ = _seed_events(env.store)
    assert cli.main(["events", run.id]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == len(env.store.events.query(run.id))
    memo = next(line for line in lines if "memo.sent" in line)
    assert "ceo" in memo and "builder" in memo and "subject=build it" in memo
    llm = next(line for line in lines if "llm.call" in line)
    assert "sk-ant" not in llm and "api_key=***" in llm
    assert all(len(line) < 220 for line in lines)
    assert lines[0].split()[0] == "1" and "run.started" in lines[0] and "owner" in lines[0]


def test_events_json_and_type_filter(env: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    run, ceo, _ = _seed_events(env.store)
    assert cli.main(["events", run.id, "--json", "--type", "llm.call"]) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(rows) == 1
    assert rows[0]["type"] == "llm.call" and rows[0]["actor_name"] == "ceo"
    assert rows[0]["payload"]["api_key"] == "***"
    assert rows[0]["actor_id"] == ceo.id and isinstance(rows[0]["seq"], int)


def test_events_follow_stops_at_terminal_status(env: SimpleNamespace, capsys: pytest.CaptureFixture[str],
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    run, ceo, _ = _seed_events(env.store)
    log = env.store.events
    seen_stop: list[bool] = []

    def subscribe(run_id: str, *, after_seq: int = 0, poll_interval_s: float = 0.5, stop: Any = None):
        yield from log.query(run_id, after_seq=after_seq)
        # the run finishes while we follow; one more event lands after the last poll
        env.store.set_run_status(run_id, "finished", actor_id="system")
        seen_stop.append(stop())

    monkeypatch.setattr(log, "subscribe", subscribe)
    assert cli.main(["events", run.id, "--follow"]) == 0
    out = capsys.readouterr().out
    assert seen_stop == [True]
    assert "run.finished" in out  # drained after the subscription ended
    assert out.count("run.started") == 1  # no duplicates


def test_events_unknown_run(env: SimpleNamespace) -> None:
    assert cli.main(["events", "nope"]) == 2


def test_summarize_payload_truncates() -> None:
    s = cli.summarize_payload({"text": "a" * 500, "n": 3})
    assert len(s) <= 120 and s.startswith("text=aaa")
    assert cli.summarize_payload({}) == ""
    assert cli.redact({"nested": [{"password": "p"}], "v": "token sk-abcdefghijk1"}) == {
        "nested": [{"password": "***"}], "v": "token ***"}
