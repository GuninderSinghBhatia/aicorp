"""V4 `aicorp replay`: a real run (scripted fake LLM, real store) replayed from its log, and
proof that replay never builds or calls an LLM (Part D V4: "Replay reproduces what
happened without calling any LLM")."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aicorp import cli
from aicorp.bus import replay
from aicorp.config import FAKE_MODEL, Settings
from aicorp.demo import DEMO_GOAL, build_demo_llm
from aicorp.models.org import Limits
from aicorp.runtime.company import Company, RunReport
from aicorp.services import build_services

EPS = 1e-9


def _settings(home: Path) -> Settings:
    """Same isolation as tests/conftest.py `settings`, for a module-scoped run."""
    s = Settings(
        home=home,
        limits=Limits(company_budget_usd=1.0),
        role_models={"ceo": FAKE_MODEL, "tester": FAKE_MODEL, "default": FAKE_MODEL},
        meeting_triggers=[],
    )
    s.ensure_dirs()
    return s


@pytest.fixture(scope="module")
def recorded(tmp_path_factory: pytest.TempPathFactory) -> tuple[Settings, RunReport]:
    """The V1 todo demo run to its end on real components (built once per module). The
    replay checks compare against this report, so they hold whatever the run's outcome."""
    settings = _settings(tmp_path_factory.mktemp("replay") / "home")
    services = build_services(settings, llm=build_demo_llm())
    company = Company(services)
    report = company.approve(company.start(DEMO_GOAL).run_id)
    services.store.close()
    assert report.status in ("finished", "failed", "halted")
    return settings, report


@pytest.fixture
def finished_run(recorded: tuple[Settings, RunReport],
                 monkeypatch: pytest.MonkeyPatch) -> RunReport:
    settings, report = recorded
    monkeypatch.setenv("AICORP_HOME", str(settings.home))
    return report


@pytest.fixture
def run_settings(recorded: tuple[Settings, RunReport]) -> Settings:
    return recorded[0]


@pytest.fixture
def no_llm(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make any LLM construction, LLM call or services build raise (and record it)."""
    import aicorp.services as services_mod
    from aicorp.runtime import fake_llm, llm

    hits: list[str] = []

    def trap(what: str) -> Any:
        def boom(*args: Any, **kwargs: Any) -> Any:
            hits.append(what)
            raise AssertionError(f"replay touched the LLM: {what}")
        return boom

    monkeypatch.setattr(llm.LangChainLLM, "__init__", trap("LangChainLLM()"))
    monkeypatch.setattr(llm.LangChainLLM, "call", trap("LangChainLLM.call"))
    monkeypatch.setattr(fake_llm.FakeLLM, "__init__", trap("FakeLLM()"))
    monkeypatch.setattr(fake_llm.FakeLLM, "call", trap("FakeLLM.call"))
    monkeypatch.setattr(services_mod, "build_services", trap("build_services"))
    monkeypatch.setattr(cli, "build_services", trap("cli.build_services"))
    return hits


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = cli.main(argv)
    out = capsys.readouterr()
    return code, out.out, out.err


def test_replay_human_view(finished_run: RunReport, no_llm: list[str],
                           capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = _run(["replay", finished_run.run_id], capsys)
    assert code == 0, out
    assert f"Replay of run {finished_run.run_id} at end" in out
    assert f"Goal:      {DEMO_GOAL}" in out
    assert f"Status:    {finished_run.status}" in out
    assert f"${finished_run.spent_usd:.4f} of ${finished_run.cap_usd:.4f} cap" in out
    assert "Killed:    no" in out
    for name in ("ceo [ceo]", "  planner [planner]", "  builder [builder]",
                 "tester [tester, protected]", "hr [hr, protected]"):
        assert name in out
    assert "Memos (last" in out and "Meetings (0)" in out
    word = "PASSED" if finished_run.verdict and finished_run.verdict.passed else "FAILED"
    assert f"Verdict:   {word}" in out
    assert "todo.py" in out
    assert no_llm == []


def test_replay_json_matches_store(finished_run: RunReport, run_settings: Settings,
                                   no_llm: list[str],
                                   capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = _run(["replay", finished_run.run_id, "--json"], capsys)
    assert code == 0
    data = json.loads(out)
    assert data["run_id"] == finished_run.run_id
    assert data["status"] == finished_run.status
    assert abs(data["spent_usd"] - finished_run.spent_usd) < EPS
    names = {a["name"]: a for a in data["agents"].values()}
    for name, usd in finished_run.spend_by_agent.items():
        assert abs(names[name]["spent_usd"] - usd) < EPS
    assert data["verdict"]["passed"] is finished_run.verdict.passed
    snap = replay.snapshot(replay.load_events(run_settings, finished_run.run_id))
    assert data == snap.model_dump(mode="json")
    assert no_llm == []


def test_replay_at_seq(finished_run: RunReport, run_settings: Settings, no_llm: list[str],
                       capsys: pytest.CaptureFixture[str]) -> None:
    events = replay.load_events(run_settings, finished_run.run_id)
    gate = next(e for e in events if e.type == "human.interrupt")
    code, out, _ = _run(["replay", finished_run.run_id, "--at", str(gate.seq), "--json"],
                        capsys)
    assert code == 0
    data = json.loads(out)
    assert data["status"] == "awaiting_approval"
    assert data["pending"]["kind"] == "org_approval" and data["pending"]["seq"] == gate.seq
    assert data["last_seq"] == gate.seq
    assert data == replay.snapshot(events, at_seq=gate.seq).model_dump(mode="json")

    code, out, _ = _run(["replay", finished_run.run_id, "--at", str(gate.seq)], capsys)
    assert code == 0
    assert f"at seq {gate.seq}" in out and "Status:    awaiting_approval" in out
    assert "Pending:   org_approval" in out
    assert no_llm == []


def test_replay_step(finished_run: RunReport, run_settings: Settings, no_llm: list[str],
                     capsys: pytest.CaptureFixture[str]) -> None:
    events = replay.load_events(run_settings, finished_run.run_id)
    code, out, _ = _run(["replay", finished_run.run_id, "--step"], capsys)
    assert code == 0
    lines = out.splitlines()
    step_lines = lines[: len(events)]
    assert len(step_lines) == len(events)
    for event, line in zip(events, step_lines):
        assert line.split()[0] == str(event.seq)
        assert event.type.value in line
    assert "run.started" in step_lines[0] and "| planning" in step_lines[0]
    hired = next(line for line in step_lines if "agent.hired" in line and "planner" in line)
    assert hired.split()[2] == "ceo"  # actor shown by name
    assert f"| {finished_run.status}" in step_lines[-1]
    assert lines[-1].startswith(f"Status at seq {events[-1].seq}: {finished_run.status}")

    # --step stops at --at; --step --json gives one JSON object per event
    mid = events[len(events) // 2].seq
    code, out, _ = _run(["replay", finished_run.run_id, "--step", "--json", "--at",
                         str(mid)], capsys)
    assert code == 0
    rows = [json.loads(line) for line in out.splitlines()]
    assert [r["seq"] for r in rows] == [e.seq for e in events if e.seq <= mid]
    assert rows[0]["type"] == "run.started" and rows[0]["status"] == "planning"
    assert no_llm == []


def test_replay_unknown_run_and_bad_at(finished_run: RunReport, run_settings: Settings,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = _run(["replay", "NOPE"], capsys)
    assert code == 2 and "unknown run" in err
    events = replay.load_events(run_settings, finished_run.run_id)
    for bad in (str(events[0].seq - 1), str(events[-1].seq + 1), "-5"):
        code, _, err = _run(["replay", finished_run.run_id, "--at", bad], capsys)
        assert code == 2, bad
        assert "--at" in err
    code, _, _ = _run(["replay", finished_run.run_id, "--at", "abc"], capsys)
    assert code == 2  # argparse type error


def test_replay_unknown_run_with_no_database(tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    home = tmp_path / "empty_home"
    monkeypatch.setenv("AICORP_HOME", str(home))
    code, _, err = _run(["replay", "R1"], capsys)
    assert code == 2 and "unknown run" in err
    assert not (home / "aicorp.sqlite").exists()


@pytest.fixture
def waiting_run(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> RunReport:
    """A run stopped at the org-approval gate (built before the no_llm traps go up)."""
    services = build_services(settings, llm=build_demo_llm())
    report = Company(services).start(DEMO_GOAL)
    services.store.close()
    assert report.awaiting_approval
    monkeypatch.setenv("AICORP_HOME", str(settings.home))
    return report


def test_replay_of_a_run_waiting_for_approval(waiting_run: RunReport, no_llm: list[str],
                                              capsys: pytest.CaptureFixture[str]) -> None:
    report = waiting_run
    code, out, _ = _run(["replay", report.run_id], capsys)
    assert code == 0
    assert "Status:    awaiting_approval" in out and "Pending:   org_approval" in out
    code, out, _ = _run(["replay", report.run_id, "--json"], capsys)
    assert code == 0
    data = json.loads(out)
    assert data["status"] == "awaiting_approval" and data["pending"]["kind"] == "org_approval"
    assert data["proposal"]["roles"]
    assert no_llm == []


def test_load_events_needs_no_llm(finished_run: RunReport, run_settings: Settings,
                                  no_llm: list[str]) -> None:
    events = replay.load_events(run_settings, finished_run.run_id)
    seqs = [e.seq for e in events]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert events[0].type == "run.started" and events[-1].run_id == finished_run.run_id
    assert all(e.run_id == finished_run.run_id for e in events)
    snap = replay.snapshot(events)
    assert snap.status == finished_run.status
    assert snap.failure_reason == finished_run.failure_reason
    assert no_llm == []
