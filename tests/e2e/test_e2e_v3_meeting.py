"""V3 end-to-end (S1 Meetings), updated for work modes (2026-12-04): the V1 todo demo
company on REAL components with meetings on. Meetings are agents only: the team meets at
each trigger with no owner seat, the transcript, notes and decision land in the event log,
the decision memo reaches the CEO, and the tester still passes.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from aicorp import cli
from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL, build_demo_llm
from aicorp.models.events import EventType
from aicorp.runtime.company import Company
from aicorp.services import build_services

ALL_TRIGGERS = ["after_planning", "first_build", "before_delivery"]
NOTE_KEYS = {"decided", "who", "cut", "risks"}


def _no_owner_seat(events: list) -> None:
    assert not [e for e in events if e.type == EventType.HUMAN_INTERRUPT
                and e.payload.get("kind") == "meeting"]
    assert not [e for e in events if e.type == EventType.MEETING_MESSAGE and e.actor_id == "owner"]


def test_agents_meet_without_the_owner_and_run_finishes(settings: Settings) -> None:
    settings.meeting_triggers = list(ALL_TRIGGERS)
    services = build_services(settings, llm=build_demo_llm())
    company = Company(services)
    started = company.start(DEMO_GOAL)
    assert started.awaiting_approval
    report = company.approve(started.run_id)
    run_id = report.run_id
    assert report.pending is None  # nothing waits on the owner after approval
    assert report.status == "finished", report.failure_reason
    assert report.verdict is not None and report.verdict.passed and report.verdict.exit_code == 0
    assert (Path(report.workspace) / "todo.py").is_file()

    events = services.store.events.query(run_id)
    started_m = [e for e in events if e.type == EventType.MEETING_STARTED]
    assert [e.payload["trigger"] for e in started_m] == ALL_TRIGGERS
    msgs = [e for e in events if e.type == EventType.MEETING_MESSAGE]
    assert msgs and all(e.payload["meeting_id"] in {m.id for m in started_m} for e in msgs)
    _no_owner_seat(events)
    decisions = [e for e in events if e.type == EventType.MEETING_DECISION]
    assert [d.payload["meeting_id"] for d in decisions] == [m.id for m in started_m]
    assert all(set(d.payload["notes"]) == NOTE_KEYS for d in decisions)
    assert all(not d.payload.get("owner_input") for d in decisions)

    ceo = next(a for a in services.store.list_agents(run_id) if a.role == "ceo")
    memos = [m for m in services.store.list_memos(run_id) if m.kind == "decision"]
    assert len(memos) == 3
    assert all(m.from_id == "system" and m.to_id == ceo.id for m in memos)
    types = [e.type for e in events]
    assert types.index(EventType.MEETING_DECISION) < types.index(EventType.TEST_VERDICT)
    assert types.index(EventType.TEST_VERDICT) < types.index(EventType.RUN_FINISHED)


RUN_ID = re.compile(r"run_id: (\S+)")


def test_cli_run_yes_fake_meets_without_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                              capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("AICORP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AICORP_MEETINGS", ",".join(ALL_TRIGGERS))
    assert cli.main(["run", DEMO_GOAL, "--fake", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "Verdict: PASSED" in out
    assert "(owner skips)" not in out
    run_id = RUN_ID.search(out).group(1)  # type: ignore[union-attr]

    services = build_services(Settings.from_env(), llm=build_demo_llm())
    events = services.store.events.query(run_id)
    assert [e.payload["trigger"] for e in events if e.type == EventType.MEETING_STARTED] == ALL_TRIGGERS
    assert len([e for e in events if e.type == EventType.MEETING_DECISION]) == 3
    _no_owner_seat(events)
    assert services.store.get_run(run_id).status == "finished"


def test_cli_content_demo_runs_to_the_end_after_approve(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    """V3 demo through the CLI with no TTY: `run --fake --demo content` (CEO picks the
    content studio) stops for approval; `approve` runs to the end, kickoff meeting included,
    with the scripted LLM (never a real provider) and no owner seat."""
    from aicorp.demo import CONTENT_DEMO_GOAL

    monkeypatch.setenv("AICORP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AICORP_MEETINGS", "after_planning")
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: False)
    flags = ["--fake", "--demo", "content"]
    assert cli.main(["run", CONTENT_DEMO_GOAL, *flags]) == 0
    out = capsys.readouterr().out
    run_id = RUN_ID.search(out).group(1)  # type: ignore[union-attr]
    assert f"aicorp approve {run_id} --fake --demo content" in out
    assert cli.main(["approve", run_id, *flags]) == 0
    out = capsys.readouterr().out
    assert "aicorp say" not in out
    assert "Verdict: PASSED" in out

    services = build_services(Settings.from_env(), llm=build_demo_llm())
    events = services.store.events.query(run_id)
    [selected] = [e for e in events if e.type == EventType.ORG_TEMPLATE_SELECTED]
    assert selected.payload["template"] == "content_studio"
    [decision] = [e for e in events if e.type == EventType.MEETING_DECISION]
    assert set(decision.payload["notes"]) == NOTE_KEYS
    _no_owner_seat(events)
    assert services.store.get_run(run_id).status == "finished"


def test_cli_closed_stdin_does_not_reject(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str]) -> None:
    """A 'TTY' whose stdin is closed (NUL on Windows) leaves the run awaiting approval."""
    monkeypatch.setenv("AICORP_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)

    def eof(_prompt: str = "") -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    assert cli.main(["run", DEMO_GOAL, "--fake"]) == 0
    out = capsys.readouterr().out
    run_id = RUN_ID.search(out).group(1)  # type: ignore[union-attr]
    assert f"aicorp approve {run_id} --fake" in out
    services = build_services(Settings.from_env(), llm=build_demo_llm())
    assert services.store.get_run(run_id).status != "failed"
    assert not [e for e in services.store.events.query(run_id)
                if e.type == EventType.ORG_APPROVED]
