"""V5 S4 acceptance: "Runs resume correctly after a process restart".

A fake-LLM run starts in a subprocess (the real `aicorp run --yes --fake` code path), the
process is HARD killed in the middle of the build (inside the builder's LLM call that comes
after it wrote todo.py and test_todo.py, ran the tests and memoed the CEO), and
`aicorp resume <run_id> --fake` in a new process finishes the run with a passing verdict
and a consistent ledger: no double charges, no duplicated memos, no duplicated artifacts.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import pytest

from aicorp.demo import DEMO_GOAL
from aicorp.models.events import EventType

# The child: the real CLI `run --yes --fake`, with the scripted LLM wrapped so the
# builder's 5th call (its closing reply, after every tool effect of its turn) signals the
# parent and then hangs until it is killed.
CHILD = r"""
import sys, time
from pathlib import Path
from aicorp import cli

marker = Path(sys.argv[1])
orig = cli._services


class HangingLLM:
    def __init__(self, inner):
        self.inner = inner
        self.scripts = inner.scripts
        self.builder_calls = 0

    def call(self, agent, messages, tools):
        if agent.name == "builder":
            self.builder_calls += 1
            if self.builder_calls == 5:
                marker.write_text("hanging", encoding="utf-8")
                time.sleep(3600)
        return self.inner.call(agent, messages, tools)


def hooked(settings, **kw):
    services = orig(settings, **kw)
    services.llm = HangingLLM(services.llm)
    return services


cli._services = hooked
raise SystemExit(cli.main(["run", sys.argv[2], "--yes", "--fake"]))
"""

RESUME = r"""
import sys
from aicorp.cli import main
raise SystemExit(main(["resume", sys.argv[1], "--fake"]))
"""


def _env(home: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.update({"AICORP_HOME": str(home), "AICORP_MEETINGS": "", "AICORP_SANDBOX": "subprocess",
                "PYTHONIOENCODING": "utf-8"})
    for key in ("AICORP_DATABASE_URL", "AICORP_LLM_CACHE", "AICORP_MODEL_FALLBACK"):
        env.pop(key, None)
    return env


def _store(home: Path):  # noqa: ANN202 - a Services bundle on the run's home
    from aicorp.config import Settings
    from aicorp.services import build_services
    from aicorp.runtime.fake_llm import FakeLLM

    settings = Settings(home=home)
    return build_services(settings, llm=FakeLLM())


def test_hard_kill_mid_build_then_resume_finishes(tmp_path: Path) -> None:
    home = tmp_path / "home"
    marker = tmp_path / "hanging.txt"
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(marker), DEMO_GOAL],
        env=_env(home), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 180
        while not marker.exists():
            assert child.poll() is None, "the run ended before the builder's 5th call"
            assert time.monotonic() < deadline, "the builder never reached its 5th call"
            time.sleep(0.1)
        time.sleep(0.3)  # let the checkpointer's background writes settle, as in a real crash
    finally:
        child.kill()  # hard kill (TerminateProcess / SIGKILL): no cleanup runs
        child.wait(timeout=30)

    services = _store(home)
    (run,) = services.store.list_runs()
    assert run.status == "running"
    before = services.store.events.query(run.id)
    builder_memos_before = [m for m in services.store.list_memos(run.id)
                            if m.subject == "todo app built, tests pass"]
    assert len(builder_memos_before) == 1  # sent before the kill

    res = subprocess.run(
        [sys.executable, "-c", RESUME, run.id], env=_env(home),
        capture_output=True, text=True, encoding="utf-8", timeout=240,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Verdict: PASSED" in res.stdout, res.stdout + res.stderr
    assert "Status: finished" in res.stdout

    services = _store(home)
    store = services.store
    assert store.get_run(run.id).status == "finished"
    events = store.events.query(run.id)
    assert len(events) > len(before)
    resumed = [e for e in events if e.type == EventType.RUN_RESUMED]
    assert len(resumed) == 1 and resumed[0].actor_id == "system"

    # No duplicated memos: every (sender, recipient, subject, body) delivered once.
    memos = store.list_memos(run.id)
    keys = Counter((m.from_id, m.to_id, m.kind, m.subject, m.body) for m in memos)
    assert all(n == 1 for n in keys.values()), keys
    sent = [e for e in events if e.type == EventType.MEMO_SENT]
    assert len(sent) == len(memos)

    # No duplicated artifacts: the replayed writes of identical content were no-ops.
    arts = Counter((a.path, a.sha256) for a in store.list_artifacts(run.id))
    assert all(n == 1 for n in arts.values()), arts
    written = [e for e in events if e.type == EventType.ARTIFACT_WRITTEN]
    assert len(written) == len(store.list_artifacts(run.id))

    # Consistent ledger: one charge per successful LLM call, the same dollars in the ledger
    # table, the budget.charged events and the llm.call events; nothing charged twice.
    calls = [e for e in events if e.type == EventType.LLM_CALL and not e.payload.get("error")]
    charges = [e for e in events if e.type == EventType.BUDGET_CHARGED]
    assert len(charges) == len(calls)
    ledger_usd = store.run_spent(run.id)
    assert ledger_usd == pytest.approx(sum(e.cost_usd for e in charges))
    assert ledger_usd == pytest.approx(sum(e.cost_usd for e in calls))
    assert ledger_usd == pytest.approx(services.ledger.company_spent(run.id))
    assert ledger_usd <= run.company_budget_usd
    for agent_id, usd in store.spend_by_agent(run.id).items():
        assert usd == pytest.approx(sum(e.cost_usd for e in charges if e.actor_id == agent_id))

    # The verdict really passed and the deliverable is in the workspace.
    verdicts = [e for e in events if e.type == EventType.TEST_VERDICT]
    assert verdicts and verdicts[-1].payload["passed"] is True
    ws = home / "workspaces" / run.id
    assert (ws / "todo.py").is_file() and (ws / "test_todo.py").is_file()


def test_resume_of_a_finished_run_is_refused(tmp_path: Path) -> None:
    home = tmp_path / "home"
    run_cmd = r"""
import sys
from aicorp.cli import main
raise SystemExit(main(["run", sys.argv[1], "--yes", "--fake"]))
"""
    res = subprocess.run([sys.executable, "-c", run_cmd, DEMO_GOAL], env=_env(home),
                         capture_output=True, text=True, encoding="utf-8", timeout=240)
    assert res.returncode == 0, res.stdout + res.stderr
    services = _store(home)
    (run,) = services.store.list_runs()
    assert run.status == "finished"
    res = subprocess.run([sys.executable, "-c", RESUME, run.id], env=_env(home),
                         capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert res.returncode == 2
    assert "already ended" in res.stderr
    assert not services.store.events.query(run.id, types=[EventType.RUN_RESUMED])
