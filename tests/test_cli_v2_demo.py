"""`aicorp run ... --fake --demo shortener` on REAL components (SQLite store, governance,
LangGraph runtime, tools, workspace): the documented one-run V2 demo, and the
fresh-process approve path."""

from __future__ import annotations

from pathlib import Path

import pytest

from aicorp import cli
from aicorp.config import Settings
from aicorp.demo import FREEZE_DEMO_BUDGET_USD, V2_DEMO_GOAL
from aicorp.demo.v2_script import INTERN2_NAME, INTERN_NAME
from aicorp.models.events import EventType
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.services import build_services


def _run_id(out: str) -> str:
    return next(line.split(": ", 1)[1].strip() for line in out.splitlines()
                if line.startswith("run_id: "))


def _events(run_id: str) -> list:
    services = build_services(Settings.from_env(), llm=FakeLLM())
    return services.store.events.query(run_id)


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("AICORP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AICORP_MEETINGS", "")  # V3: this V1/V2 flow predates meetings
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: False)
    return tmp_path / "home"


def test_cli_shortener_demo_shows_gap_hire_and_freeze_in_one_run(
        home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert FREEZE_DEMO_BUDGET_USD == 0.5  # documented in v2_script and scripts/demo.sh
    argv = ["run", V2_DEMO_GOAL, "--fake", "--demo", "shortener", "--yes",
            "--budget", str(FREEZE_DEMO_BUDGET_USD)]
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "Verdict: PASSED" in out
    events = _events(_run_id(out))
    kinds = [e.payload.get("kind") for e in events if e.type == EventType.MEMO_SENT]
    assert "spec_gap" in kinds and "answer" in kinds
    hired = [e.payload["name"] for e in events if e.type == EventType.AGENT_HIRED]
    assert INTERN_NAME in hired and INTERN2_NAME not in hired
    assert [e.type for e in events if e.type == EventType.FREEZE_ON] == [EventType.FREEZE_ON]
    denied = [e for e in events if e.type == EventType.TOOL_DENIED]
    assert len(denied) == 1 and "hiring_freeze" in denied[0].payload["reason"]


def test_cli_shortener_demo_approve_in_a_fresh_process(
        home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["run", V2_DEMO_GOAL, "--fake", "--demo", "shortener"]) == 0
    out = capsys.readouterr().out
    run_id = _run_id(out)
    assert f"aicorp approve {run_id} --fake --demo shortener" in out
    assert cli.main(["approve", run_id, "--fake", "--demo", "shortener"]) == 0
    assert "Verdict: PASSED" in capsys.readouterr().out
    hired = [e.payload["name"] for e in _events(run_id) if e.type == EventType.AGENT_HIRED]
    assert INTERN_NAME in hired and INTERN2_NAME in hired  # default cap: no freeze
