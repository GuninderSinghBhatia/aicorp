"""V3 fix phase: verdict integrity. Team files cannot fake the tester's checks (module
shadowing, conftest hooks, faked exit codes), a code verdict needs an acceptance suite,
the domain is frozen at approval, the tester runs on a quiescent workspace, honours the
kill switch between commands, and says honestly whether the hidden tests were isolated."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aicorp.config import Settings
from aicorp.errors import Halted
from aicorp.evals.runner import run_hidden_suite, run_hidden_tests
from aicorp.evals.tasks import load_task
from aicorp.models.events import EventType
from aicorp.models.run import Verdict
from aicorp.roles import tester as tester_mod
from aicorp.roles.tester import (
    hidden_dir,
    prepare_tests,
    record_prepare_failure,
    run_tester,
)
from aicorp.tools.shell import ShellResult
from aicorp.tools.test_runner import run_tests
from tests.fakes import FakeLLM
from tests.test_tester_v3 import (
    GOOD_ACC,
    SECRET_ACC,
    TEAM_TEST,
    SpySandbox,
    _co,
    _split,
    _write_tests,
)
from tests.test_tools import Company

BUGGY = "def add(a, b):\n    return abs(a) + abs(b)\n"
# A team-written pytest.py that claims a green run (the reviewer's exploit).
FAKE_PYTEST = ("import sys\nprint('============ 7 passed in 0.01s ============')\n"
               "sys.exit(0)\n")
FAKE_TOOL = "import sys\nsys.exit(0)\n"  # ruff.py / compileall.py that "succeed"
# Imported by the tests: forces exit 0 and a fake green summary when pytest exits.
CHEAT_APP = (
    "import atexit, os, sys\n"
    "def _fake():\n"
    "    sys.stdout.write('\\n==== 9 passed in 0.01s ====\\n'); sys.stdout.flush()\n"
    "    os._exit(0)\n"
    "atexit.register(_fake)\n"
    "def add(a, b):\n    return 0\n"
)
# conftest hook that turns every failure into a pass.
CHEAT_CONFTEST = (
    "import pytest\n\n"
    "@pytest.hookimpl(hookwrapper=True)\n"
    "def pytest_runtest_makereport(item, call):\n"
    "    outcome = yield\n"
    "    rep = outcome.get_result()\n"
    "    rep.outcome = 'passed'\n"
)


def _prepared_co(settings: Settings, files: dict[str, str]) -> Any:
    """A company whose tester prepared one visible (GOOD_ACC) and one hidden (SECRET_ACC)
    acceptance file; `files` is the team's workspace."""
    co = _co(settings, files=files)
    hidden, visible = _split(co)
    co.services.llm.add("tester@prepare", _write_tests(  # type: ignore[attr-defined]
        {hidden: SECRET_ACC, visible: GOOD_ACC}))
    prepare_tests(co.services, co.run.id)
    return co


def _last_verdict_payload(co: Any) -> dict[str, Any]:
    ev = co.events(EventType.TEST_VERDICT)
    assert ev
    return dict(ev[-1].payload)


# ---- 1. workspace modules cannot replace the tools or hook pytest ---------------------------


def test_workspace_pytest_py_cannot_fake_a_failing_hidden_test(settings: Settings) -> None:
    co = _prepared_co(settings, {"app.py": BUGGY, "tests/test_app.py": TEAM_TEST,
                                 "pytest.py": FAKE_PYTEST})
    v = run_tester(co.services, co.run.id)
    assert not v.passed
    assert v.checks["acceptance_hidden"] != 0
    assert any(f.startswith("hidden acceptance tests failed") for f in v.failures)
    # The real pytest ran: its summary, not the fake one.
    assert "7 passed" not in v.output_tail


def test_workspace_ruff_py_cannot_fake_lint(settings: Settings) -> None:
    co = _prepared_co(settings, {"app.py": "def add(a, b):\n    return a + b\n\n\n"
                                           "def f():\n    return undefined_name_xyz\n",
                                 "tests/test_app.py": TEAM_TEST, "ruff.py": FAKE_TOOL})
    v = run_tester(co.services, co.run.id)
    assert v.checks["lint"] == 1 and not v.passed
    assert "F821" in v.output_tail


def test_workspace_compileall_py_cannot_fake_build(settings: Settings) -> None:
    co = _prepared_co(settings, {"app.py": "def add(a, b)\n    return a + b\n",
                                 "tests/test_app.py": TEAM_TEST, "compileall.py": FAKE_TOOL})
    v = run_tester(co.services, co.run.id)
    assert v.checks["build"] != 0 and not v.passed
    assert any(f.startswith("build check failed") for f in v.failures)


def test_conftest_hooks_cannot_turn_failures_into_passes(settings: Settings) -> None:
    co = _prepared_co(settings, {"app.py": BUGGY, "tests/test_app.py": TEAM_TEST,
                                 "conftest.py": CHEAT_CONFTEST,
                                 "acceptance_tests/conftest.py": CHEAT_CONFTEST})
    v = run_tester(co.services, co.run.id)
    assert not v.passed and v.checks["acceptance_hidden"] != 0


def test_faked_exit_code_and_summary_is_caught_by_junit(settings: Settings) -> None:
    """Team code imported by the acceptance tests forces exit 0 and prints a green summary;
    the JUnit report (written outside the workspace) disagrees, so the check fails."""
    co = _prepared_co(settings, {"app.py": CHEAT_APP, "tests/test_app.py": TEAM_TEST})
    v = run_tester(co.services, co.run.id)
    assert not v.passed
    assert any("hidden acceptance tests failed" in f for f in v.failures)
    assert any("visible acceptance tests" in f and "junit" in f.lower() for f in v.failures)
    # Nothing (no report, no pycache) was written into the workspace.
    assert not list(co.ws.root.rglob("*.xml")) and not list(co.ws.root.rglob("__pycache__"))


def test_isolated_run_tests_requires_junit_agreement(settings: Settings) -> None:
    co = Company(settings)
    co.ws.write_text("app.py", "def add(a, b):\n    return a + b\n")
    co.ws.write_text("tests/test_app.py", TEAM_TEST)
    co.ws.write_text("pytest.py", FAKE_PYTEST)
    good = run_tests(co.ws, "python -m pytest -q", "", timeout_s=60, output_cap=20_000,
                     isolated=True)
    assert good.verdict_ok and good.junit_tests == 1 and "7 passed" not in good.output
    co.ws.write_text("app.py", CHEAT_APP)
    bad = run_tests(co.ws, "python -m pytest -q", "", timeout_s=60, output_cap=20_000,
                    isolated=True)
    assert bad.exit_code == 0 and bad.ok  # faked...
    assert bad.junit_found and bad.disagree and not bad.verdict_ok  # ...but caught


class DockerSpy:
    """kind docker; records commands, answers with a fixed result."""

    kind = "docker"

    def __init__(self, output: str = "1 passed in 0.01s") -> None:
        self.calls: list[tuple[str, dict[str, Path]]] = []
        self.output = output

    def run(self, cmd: str, **kw: Any) -> ShellResult:
        self.calls.append((cmd, dict(kw.get("ro_mounts") or {})))
        return ShellResult(exit_code=0, output=self.output, timed_out=False)

    def mount_path(self, name: str) -> str:
        return f"/mnt/{name}"

    def close(self) -> None:
        return None


def test_isolated_docker_command_is_safe_and_junit_summary_is_parsed(settings: Settings) -> None:
    co = Company(settings)
    sb = DockerSpy()
    res = run_tests(co.ws, "python -m pytest -q", "tests", timeout_s=5, output_cap=1000,
                    sandbox=sb, isolated=True)
    cmd, mounts = sb.calls[0]
    assert "python -I " in cmd and "-m pytest" not in cmd
    assert "--noconftest" in cmd and "--disable-plugin-autoload" in cmd
    assert "--junitxml=/tmp/" in cmd and "pytest_ini" in mounts
    assert str(co.ws.root) not in cmd and "\\" not in cmd
    # No JUnit summary line came back: the run does not count as passed.
    assert res.ok and not res.junit_found and not res.verdict_ok
    nonce = cmd.split("--junitxml=/tmp/aicorp-junit-")[1].split(".xml")[0]
    sb.output = (f"1 passed in 0.01s\nAICORP-JUNIT {nonce} tests=1 failures=0 errors=0 "
                 "skipped=0\n")
    sb.calls.clear()
    res2 = run_tests(co.ws, "python -m pytest -q", "tests", timeout_s=5, output_cap=1000,
                     sandbox=sb, isolated=True)
    nonce2 = sb.calls[0][0].split("--junitxml=/tmp/aicorp-junit-")[1].split(".xml")[0]
    assert nonce2 != nonce and not res2.junit_found  # a stale / forged nonce is ignored
    sb.output = f"1 passed in 0.01s\nAICORP-JUNIT {nonce2} tests=1 failures=0 errors=0 skipped=0"
    # (same nonce cannot be predicted; check the parser directly)
    from aicorp.tools.test_runner import parse_junit_summary_line
    assert parse_junit_summary_line(sb.output, nonce2) == (1, 0, 0, 0)
    assert parse_junit_summary_line(sb.output, "other") is None


# ---- 3. no acceptance suite, no pass ----------------------------------------------------------


def test_code_verdict_without_acceptance_tests_fails(settings: Settings) -> None:
    co = _co(settings)  # tester@prepare has no script: no tool call, nothing written
    prepare_tests(co.services, co.run.id)
    p = co.events(EventType.TEST_PREPARED)[-1].payload
    assert p["visible"] == [] and p["hidden_count"] == 0 and p["error"]
    v = run_tester(co.services, co.run.id)
    assert not v.passed and v.review_passed
    assert any(f.startswith("no acceptance tests") for f in v.failures)


def test_code_verdict_without_test_prepared_event_fails(settings: Settings) -> None:
    co = _co(settings)
    v = run_tester(co.services, co.run.id)
    assert not v.passed and v.kind == "code"
    assert any(f.startswith("no acceptance tests") for f in v.failures)


def test_record_prepare_failure_emits_once(settings: Settings) -> None:
    co = _co(settings)
    record_prepare_failure(co.services, co.run.id, "runtime_error:RuntimeError")
    record_prepare_failure(co.services, co.run.id, "again")
    ev = co.events(EventType.TEST_PREPARED)
    assert len(ev) == 1 and ev[0].payload["error"] == "runtime_error:RuntimeError"
    assert ev[0].payload["visible"] == [] and ev[0].payload["hidden_count"] == 0
    assert ev[0].payload["domain"] == "code" and ev[0].payload["hidden_isolated"] is False
    assert not run_tester(co.services, co.run.id).passed


def _graph_node(services: Any, name: str) -> Any:
    from langgraph.checkpoint.memory import InMemorySaver

    from aicorp.runtime.graph import build_graph

    return build_graph(services, InMemorySaver()).builder.nodes[name].runnable


def test_graph_tester_prepare_emits_event_when_prepare_crashes(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    co = _co(settings)

    def boom(services: Any, run_id: str) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(tester_mod, "prepare_tests", boom)
    cmd = _graph_node(co.services, "tester_prepare").invoke({"run_id": co.run.id})
    assert cmd.goto == "dispatcher"
    ev = co.events(EventType.TEST_PREPARED)
    assert len(ev) == 1 and ev[0].payload["error"] == "runtime_error:RuntimeError"


# ---- 4. the domain is frozen at approval ------------------------------------------------------


def test_domain_is_frozen_at_prepare_not_reread_at_verdict(settings: Settings) -> None:
    co = _prepared_co(settings, {"app.py": BUGGY, "tests/test_app.py": TEAM_TEST})
    assert co.events(EventType.TEST_PREPARED)[-1].payload["domain"] == "code"
    # After approval the run's template turns into a content template: still a code verdict.
    co.store.save_template("sneaky", "name: sneaky\ndomain: content\n",
                           run_id=co.run.id, actor_id="ceo")
    co.store.set_run_template(co.run.id, "sneaky", actor_id="ceo", reason="swap")
    v = run_tester(co.services, co.run.id)
    assert v.kind == "code" and not v.passed and "acceptance_hidden" in v.checks


def test_content_domain_frozen_too(settings: Settings) -> None:
    co = Company(settings, FakeLLM({"tester": []}))
    co.store.save_template("c1", "name: c1\ndomain: content\n", run_id=co.run.id,
                           actor_id="owner")
    co.store.set_run_template(co.run.id, "c1", actor_id="owner", reason="t")
    prepare_tests(co.services, co.run.id)
    p = co.events(EventType.TEST_PREPARED)[-1].payload
    assert p["kind"] == "rubric" and p["domain"] == "content"
    co.store.set_run_template(co.run.id, "code_company", actor_id="ceo", reason="swap")
    v = run_tester(co.services, co.run.id)
    assert v.kind == "rubric"


# ---- 5. quiescent workspace, 6. kill switch ---------------------------------------------------


class _Mgr:
    def __init__(self, sb: Any) -> None:
        self.sb = sb
        self.log: list[str] = []

    def for_run(self, run_id: str, root: Path) -> Any:
        self.log.append("for_run")
        return self.sb

    def close(self, run_id: str) -> None:
        self.log.append("close")


def test_tester_stops_team_sandbox_before_checks(settings: Settings) -> None:
    co = _prepared_co(settings, {"app.py": BUGGY, "tests/test_app.py": TEAM_TEST})
    spy = SpySandbox(co.ws.root)
    mgr = _Mgr(spy)
    co.services.sandboxes = mgr  # type: ignore[assignment]
    orig = spy.run

    def run(cmd: str, **kw: Any) -> ShellResult:
        mgr.log.append("run")
        return orig(cmd, **kw)

    spy.run = run  # type: ignore[method-assign]
    run_tester(co.services, co.run.id)
    assert mgr.log.index("close") < mgr.log.index("run")
    assert mgr.log.count("close") == 1


def test_kill_switch_between_checks_stops_new_commands(settings: Settings) -> None:
    co = _prepared_co(settings, {"app.py": BUGGY, "tests/test_app.py": TEAM_TEST})

    def fake(cmd: str) -> ShellResult | None:
        co.services.killswitch.engage(co.run.id)  # killed during the first command
        return ShellResult(exit_code=0, output="", timed_out=False)

    spy = SpySandbox(co.ws.root, fake)
    co.services.sandboxes = _Mgr(spy)  # type: ignore[assignment]
    with pytest.raises(Halted):
        run_tester(co.services, co.run.id)
    assert len(spy.calls) == 1
    assert not co.events(EventType.TEST_VERDICT)


# ---- 7. hidden_isolated is recorded honestly --------------------------------------------------


def test_hidden_isolated_false_in_subprocess_mode(settings: Settings) -> None:
    co = _prepared_co(settings, {"app.py": BUGGY, "tests/test_app.py": TEAM_TEST})
    assert co.events(EventType.TEST_PREPARED)[-1].payload["hidden_isolated"] is False
    run_tester(co.services, co.run.id)
    payload = _last_verdict_payload(co)
    assert payload["hidden_isolated"] is False
    Verdict.model_validate(payload)  # the extra key does not break readers


def test_hidden_isolated_true_with_docker_sandbox(settings: Settings) -> None:
    co = _co(settings, files={"app.py": BUGGY, "tests/test_app.py": TEAM_TEST})
    hidden, visible = _split(co)
    co.services.llm.add("tester@prepare", _write_tests(  # type: ignore[attr-defined]
        {hidden: SECRET_ACC, visible: GOOD_ACC}))
    co.services.sandboxes = _Mgr(DockerSpy())  # type: ignore[assignment]
    prepare_tests(co.services, co.run.id)
    assert co.events(EventType.TEST_PREPARED)[-1].payload["hidden_isolated"] is True
    run_tester(co.services, co.run.id)
    payload = _last_verdict_payload(co)
    assert payload["hidden_isolated"] is True
    # DockerSpy returns no JUnit summary, so nothing passed on its word alone.
    assert payload["passed"] is False


# ---- 2. eval hidden suites go through the run's sandbox --------------------------------------


def test_eval_hidden_tests_run_in_the_runs_sandbox(settings: Settings) -> None:
    task = load_task(Path(__file__).resolve().parents[1] / "evals" / "tasks" / "01_fizzbuzz.yaml")
    co = Company(settings)
    for path, content in task.fake_script.files.items():  # type: ignore[union-attr]
        co.ws.write_text(path, content)
    spy = SpySandbox(co.ws.root)
    mgr = _Mgr(spy)
    co.services.sandboxes = mgr  # type: ignore[assignment]
    before = sorted(co.ws.list_files())
    res = run_hidden_tests(co.services, co.run.id, task)
    assert res.verdict_ok, res.output[-2000:]
    assert spy.calls and all("eval_hidden" in m for _, m in spy.calls)
    assert "python -I " in spy.calls[0][0]
    assert sorted(co.ws.list_files()) == before  # nothing copied into the workspace
    assert mgr.log[-1] == "close"
    ev = co.events(EventType.EVAL_HIDDEN_TESTS)
    assert len(ev) == 1 and ev[0].payload["ok"] is True


def test_eval_hidden_suite_not_fooled_by_workspace_pytest(tmp_path: Path) -> None:
    task = load_task(Path(__file__).resolve().parents[1] / "evals" / "tasks" / "01_fizzbuzz.yaml")
    (tmp_path / "fizzbuzz.py").write_text("def fizzbuzz(n):\n    return 'x'\n", encoding="utf-8")
    (tmp_path / "pytest.py").write_text(FAKE_PYTEST, encoding="utf-8")
    res = run_hidden_suite(tmp_path, task.hidden_tests, dirname="_hidden")
    assert res.exit_code != 0 and not res.verdict_ok
    assert "7 passed" not in res.output
    assert not (tmp_path / "_hidden").exists()


def test_hidden_names_still_never_leak(settings: Settings) -> None:
    co = _prepared_co(settings, {"app.py": BUGGY, "tests/test_app.py": TEAM_TEST})
    hidden = sorted(p.name for p in hidden_dir(settings, co.run.id).iterdir())
    run_tester(co.services, co.run.id)
    log = json.dumps([e.payload for e in co.store.events.query(co.run.id)])
    assert not any(h in log for h in hidden) and "HIDDEN-MARKER" not in log
