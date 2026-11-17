"""V3 S2 Tester: acceptance tests from the frozen spec (visible + hidden), deterministic
checks with real exit codes (build, lint, team, visible, hidden), rubric tester, and the
guarantees that the builder cannot read hidden tests and the CEO cannot alter verdicts."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from aicorp.config import Settings
from aicorp.models.events import EventType
from aicorp.models.org import OrgProposal
from aicorp.models.run import Verdict
from aicorp.roles import tester as tester_mod
from aicorp.roles.tester import (
    hidden_dir,
    normalize_test_name,
    prepare_tests,
    run_tester,
    split_hidden,
)
from aicorp.tools.base import ROLE_TOOLS
from aicorp.tools.shell import ShellResult
from aicorp.tools.test_runner import run_tests
from aicorp.workspace.sandbox import SubprocessSandbox
from tests.fakes import FakeLLM, text, tool_call
from tests.test_tools import PASSING_TEST, Company, proposal

APP = "def add(a, b):\n    return a + b\n"
TEAM_TEST = "from app import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
GOOD_ACC = "from app import add\n\n\ndef test_acc_add():\n    assert add(2, 2) == 4\n"
SECRET_ACC = ("from app import add\n\n\ndef test_zz_secret_negative_numbers():\n"
              "    assert add(-1, -1) == -2  # HIDDEN-MARKER-42\n")
REVIEW_OK = tool_call("submit_review", {"passed": True, "failures": []})
NAMES = ["test_acceptance_a.py", "test_acceptance_b.py"]


def _write_tests(files: dict[str, str]) -> AIMessage:
    return tool_call("write_acceptance_tests", {"files": files})


def _co(settings: Settings, prepare: list[Any] | None = None,
        tester: list[Any] | None = None, files: dict[str, str] | None = None) -> Company:
    llm = FakeLLM({"tester@prepare": prepare or [], "tester": tester or [REVIEW_OK]})
    co = Company(settings, llm)
    for path, content in (files if files is not None else
                          {"app.py": APP, "tests/test_app.py": TEAM_TEST}).items():
        co.ws.write_text(path, content)
    return co


def _split(co: Company) -> tuple[str, str]:
    hidden, visible = split_hidden(co.run.id, NAMES, co.services.settings.hidden_test_fraction)
    assert len(hidden) == 1 and len(visible) == 1
    return hidden[0], visible[0]


def _prepared(co: Company) -> dict[str, Any]:
    ev = co.events(EventType.TEST_PREPARED)
    assert len(ev) == 1 and ev[0].actor_id == co.tester.id
    return ev[0].payload


def _verdict(co: Company) -> Verdict:
    ev = co.events(EventType.TEST_VERDICT)
    assert ev and ev[-1].actor_id == co.tester.id
    return Verdict.model_validate(ev[-1].payload)


# ---- prepare_tests ----------------------------------------------------------------------


def test_prepare_splits_visible_and_hidden(settings: Settings) -> None:
    files = {f"test_t{i}.py": f"def test_{i}():\n    assert True  # CONTENT-{i}\n"
             for i in range(4)}
    files.update({"../evil.py": "x", "sub/test_x.py": "x", "notatest.py": "x",
                  "/abs/test_a.py": "x", "C:/test_c.py": "x"})
    co = _co(settings, prepare=[_write_tests(files)])
    prepare_tests(co.services, co.run.id)

    p = _prepared(co)
    assert p["kind"] == "code" and p["hidden_count"] == 2 and len(p["visible"]) == 2
    assert p["rejected"] == 5
    names = sorted(f"test_acceptance_t{i}.py" for i in range(4))
    hidden, visible = split_hidden(co.run.id, names, 0.5)
    assert p["visible"] == [f"acceptance_tests/{n}" for n in visible]
    hdir = hidden_dir(settings, co.run.id)
    assert sorted(f.name for f in hdir.iterdir()) == hidden
    # Hidden files are never in the workspace: not by name, not by content.
    ws_files = co.ws.list_files()
    assert not any(Path(f).name in hidden for f in ws_files)
    all_ws = "".join((co.ws.root / f).read_text(encoding="utf-8") for f in ws_files)
    for n in hidden:
        assert (hdir / n).read_text(encoding="utf-8").split("# ")[1] not in all_ws
    assert not hdir.resolve().is_relative_to(co.ws.root.resolve())
    # Visible files are artifacts written by the tester.
    arts = co.events(EventType.ARTIFACT_WRITTEN)
    assert sorted(e.payload["path"] for e in arts) == p["visible"]
    assert all(e.actor_id == co.tester.id for e in arts)
    # Rejected paths were written nowhere.
    assert not (co.ws.root.parent / "evil.py").exists() and not (co.ws.root / "sub").exists()
    # Hidden test names never reach the event log.
    log = json.dumps([e.payload for e in co.store.events.query(co.run.id)])
    assert not any(n in log for n in hidden)


def test_prepare_uses_frozen_spec_only_and_side_identity(settings: Settings) -> None:
    co = _co(settings, prepare=[_write_tests({"test_a.py": GOOD_ACC})])
    from aicorp.models.memos import Memo
    co.store.send_memo(Memo(run_id=co.run.id, kind="status", from_id=co.agent("builder").id,
                            to_id=co.ceo.id, subject="TEAM-MEMO", body="TEAM-ONLY"))
    co.ws.write_text("SECRET_CODE.py", "WORKSPACE-ONLY = 1\n")
    prepare_tests(co.services, co.run.id)
    name, messages, tools = co.services.llm.calls[-1]  # type: ignore[attr-defined]
    assert name == "tester@prepare"
    assert [t["function"]["name"] for t in tools] == ["write_acceptance_tests"]
    seen = "\n".join(str(m.content) for m in messages)
    assert "Add two numbers." in seen and "add(1, 2) == 3" in seen
    assert "TEAM" not in seen and "WORKSPACE-ONLY" not in seen
    # Charged to the real tester.
    assert co.events(EventType.LLM_CALL)[-1].actor_id == co.tester.id


def test_split_is_deterministic_ceil() -> None:
    names = [f"test_acceptance_{i}.py" for i in range(3)]
    h1, v1 = split_hidden("run1", names, 0.5)
    assert (h1, v1) == split_hidden("run1", list(reversed(names)), 0.5)
    assert len(h1) == 2 and len(v1) == 1 and sorted(h1 + v1) == names
    assert split_hidden("r", names, 0.0) == ([], sorted(names))
    assert split_hidden("r", names, 1.0) == (sorted(names), [])
    assert split_hidden("r", [], 0.5) == ([], [])
    assert len(split_hidden("r", [f"test_{i}.py" for i in range(10)], 0.3)[0]) == 3


@pytest.mark.parametrize("path,expected", [
    ("test_x.py", "test_acceptance_x.py"),
    ("acceptance_tests/test_x.py", "test_acceptance_x.py"),
    ("test_acceptance_y.py", "test_acceptance_y.py"),
    ("../test_x.py", None), ("a/test_x.py", None), ("/test_x.py", None), ("x.py", None),
    ("test_x.txt", None), ("C:\\test_x.py", None), ("test_x .py", None),
    ("acceptance_tests/../test_x.py", None),
])
def test_normalize_test_name(path: str, expected: str | None) -> None:
    assert normalize_test_name(path) == expected


def test_prepare_with_nothing_written_continues(settings: Settings) -> None:
    co = _co(settings, prepare=[text("I would rather not.")])
    prepare_tests(co.services, co.run.id)
    p = _prepared(co)
    assert p["visible"] == [] and p["hidden_count"] == 0
    assert not (co.ws.root / "acceptance_tests").exists()
    # Idempotent: a second call does nothing (no new LLM call, no new event).
    n = len(co.services.llm.calls)  # type: ignore[attr-defined]
    prepare_tests(co.services, co.run.id)
    assert len(co.services.llm.calls) == n and len(co.events(EventType.TEST_PREPARED)) == 1  # type: ignore[attr-defined]
    # The tester still produces a verdict with only build/lint/team checks, and it FAILS:
    # a code verdict cannot pass without the tester's own acceptance suite (fail closed).
    v = run_tester(co.services, co.run.id)
    assert set(v.checks) == {"build", "lint", "team_tests"}
    assert not v.passed and any("no acceptance tests were prepared" in f for f in v.failures)


def test_builder_cannot_read_hidden_tests(settings: Settings) -> None:
    co = _co(settings)
    hidden, visible = _split(co)
    co.services.llm.add("tester@prepare", _write_tests(  # type: ignore[attr-defined]
        {hidden: SECRET_ACC, visible: GOOD_ACC}))
    prepare_tests(co.services, co.run.id)
    hfile = hidden_dir(settings, co.run.id) / hidden
    assert hfile.is_file()
    rel = Path("..", "..", "tester", co.run.id, "hidden", hidden).as_posix()
    for path in (str(hfile), hfile.as_posix(), rel, f"acceptance_tests/{hidden}"):
        res = co.call("builder", "read_file", {"path": path})
        assert not res.ok and "HIDDEN-MARKER" not in res.output
    listing = co.call("builder", "list_files", {})
    assert listing.ok and hidden not in listing.output and visible in listing.output


# ---- run_tester: deterministic checks --------------------------------------------------------


def test_verdict_has_real_exit_codes_for_all_checks(settings: Settings) -> None:
    co = _co(settings)
    hidden, visible = _split(co)
    co.services.llm.add("tester@prepare", _write_tests(  # type: ignore[attr-defined]
        {hidden: GOOD_ACC.replace("acc_add", "acc_hidden"), visible: GOOD_ACC}))
    prepare_tests(co.services, co.run.id)
    v = run_tester(co.services, co.run.id)
    assert v.passed and v.review_passed and v.kind == "code"
    assert v.checks == {"build": 0, "lint": 0, "team_tests": 0, "acceptance_visible": 0,
                        "acceptance_hidden": 0}
    assert list(v.checks) == ["build", "lint", "team_tests", "acceptance_visible",
                              "acceptance_hidden"]
    assert _verdict(co) == v
    # Nothing from the hidden dir was copied into the workspace.
    assert not any(Path(f).name == hidden for f in co.ws.list_files())


def test_passing_team_tests_but_failing_hidden_fails_without_leaking(settings: Settings) -> None:
    buggy = "def add(a, b):\n    return abs(a) + abs(b)\n"
    co = _co(settings, files={"app.py": buggy, "tests/test_app.py": TEAM_TEST})
    hidden, visible = _split(co)
    co.services.llm.add("tester@prepare", _write_tests(  # type: ignore[attr-defined]
        {hidden: SECRET_ACC, visible: GOOD_ACC}))
    prepare_tests(co.services, co.run.id)
    v = run_tester(co.services, co.run.id)
    assert not v.passed and v.review_passed
    assert v.checks["team_tests"] == 0 and v.checks["acceptance_visible"] == 0
    assert v.checks["acceptance_hidden"] == 1
    assert "hidden acceptance tests failed: 1" in v.failures
    # No hidden name, test name or content anywhere the team (or CEO) can see.
    secrets = (hidden, hidden.removesuffix(".py"), "secret_negative", "HIDDEN-MARKER")
    memo = co.store.unread_memos(co.ceo.id)[0]
    log = json.dumps([e.payload for e in co.store.events.query(co.run.id)])
    _, messages, _ = co.services.llm.calls[-1]  # type: ignore[attr-defined]
    review_seen = "\n".join(str(m.content) for m in messages)
    for where in (v.model_dump_json(), memo.subject + memo.body, log, review_seen):
        assert not any(s in where for s in secrets), where


def test_syntax_error_fails_build_check(settings: Settings) -> None:
    co = _co(settings, files={"app.py": "def add(a, b)\n    return a + b\n",
                              "tests/test_ok.py": PASSING_TEST})
    v = run_tester(co.services, co.run.id)
    assert not v.passed and v.checks["build"] != 0
    assert any(f.startswith("build check failed") for f in v.failures)
    assert "[build]" in v.output_tail and "app.py" in v.output_tail
    # compileall wrote no __pycache__ into the workspace.
    assert not list(co.ws.root.rglob("__pycache__"))


def test_lint_failure_fails_verdict(settings: Settings) -> None:
    co = _co(settings, files={"app.py": "def f():\n    return undefined_name_xyz\n",
                              "tests/test_ok.py": PASSING_TEST})
    v = run_tester(co.services, co.run.id)
    assert v.checks["build"] == 0 and v.checks["team_tests"] == 0
    assert v.checks["lint"] == 1 and not v.passed and v.review_passed
    assert any(f.startswith("lint check failed") for f in v.failures)
    assert "F821" in v.output_tail


def test_workspace_ruff_config_cannot_hide_lint_errors(settings: Settings) -> None:
    co = _co(settings, files={"app.py": "def f():\n    return undefined_name_xyz\n",
                              "tests/test_ok.py": PASSING_TEST,
                              "ruff.toml": "exclude = ['*']\n", ".gitignore": "app.py\n"})
    assert run_tester(co.services, co.run.id).checks["lint"] == 1


def test_tampered_visible_acceptance_tests_fail(settings: Settings) -> None:
    co = _co(settings)
    hidden, visible = _split(co)
    co.services.llm.add("tester@prepare", _write_tests(  # type: ignore[attr-defined]
        {hidden: GOOD_ACC, visible: GOOD_ACC}))
    prepare_tests(co.services, co.run.id)
    co.ws.write_text(f"acceptance_tests/{visible}", "def test_ok():\n    pass\n")
    v = run_tester(co.services, co.run.id)
    assert not v.passed and v.checks["acceptance_visible"] == 0
    assert any("modified or deleted" in f and visible in f for f in v.failures)


def test_missing_hidden_suite_fails(settings: Settings) -> None:
    co = _co(settings)
    hidden, visible = _split(co)
    co.services.llm.add("tester@prepare", _write_tests(  # type: ignore[attr-defined]
        {hidden: GOOD_ACC, visible: GOOD_ACC}))
    prepare_tests(co.services, co.run.id)
    import shutil
    shutil.rmtree(hidden_dir(settings, co.run.id))
    v = run_tester(co.services, co.run.id)
    assert not v.passed and "acceptance_hidden" not in v.checks
    assert any(f.startswith("hidden acceptance tests failed") for f in v.failures)


# ---- sandbox plumbing ------------------------------------------------------------------------


class SpySandbox(SubprocessSandbox):
    """Real subprocess sandbox that records every command and its ro_mounts, optionally
    faking the result of some commands."""

    def __init__(self, root: Path, fake: Callable[[str], ShellResult | None] | None = None):
        super().__init__(root)
        self.calls: list[tuple[str, dict[str, Path]]] = []
        self.fake = fake

    def run(self, cmd: str, **kw: Any) -> ShellResult:  # type: ignore[override]
        self.calls.append((cmd, dict(kw.get("ro_mounts") or {})))
        if self.fake and (res := self.fake(cmd)) is not None:
            return res
        return super().run(cmd, **kw)


class _Mgr:
    def __init__(self, sb: Any) -> None:
        self.sb = sb

    def for_run(self, run_id: str, root: Path) -> Any:
        return self.sb


def test_all_tester_commands_go_through_the_sandbox_hidden_read_only(settings: Settings) -> None:
    co = _co(settings)
    hidden, visible = _split(co)
    co.services.llm.add("tester@prepare", _write_tests(  # type: ignore[attr-defined]
        {hidden: GOOD_ACC, visible: GOOD_ACC}))
    prepare_tests(co.services, co.run.id)
    spy = SpySandbox(co.ws.root)
    co.services.sandboxes = _Mgr(spy)  # type: ignore[assignment]
    v = run_tester(co.services, co.run.id)
    assert v.passed and len(spy.calls) == 5
    hdir = hidden_dir(settings, co.run.id)
    hidden_calls = [(c, m) for c, m in spy.calls if "hidden" in m]
    assert len(hidden_calls) == 1
    cmd, mounts = hidden_calls[0]
    assert mounts["hidden"] == hdir and str(hdir) in cmd
    assert "pytest_ini" in mounts and "--rootdir ." in cmd
    assert all("pytest_ini" in m for c, m in spy.calls if "-m pytest" in c)


def test_lint_skipped_with_note_when_ruff_missing(settings: Settings) -> None:
    co = _co(settings)
    hidden, visible = _split(co)
    co.services.llm.add("tester@prepare", _write_tests(  # type: ignore[attr-defined]
        {hidden: GOOD_ACC.replace("acc_add", "acc_hidden"), visible: GOOD_ACC}))
    prepare_tests(co.services, co.run.id)

    def fake(cmd: str) -> ShellResult | None:
        if "ruff" in cmd:
            return ShellResult(exit_code=1, output="python: No module named ruff",
                               timed_out=False)
        return None

    co.services.sandboxes = _Mgr(SpySandbox(co.ws.root, fake))  # type: ignore[assignment]
    v = run_tester(co.services, co.run.id)
    assert v.passed and "lint" not in v.checks
    assert "lint check skipped" in v.output_tail


class DockerLikeSandbox:
    """Records commands; mounts appear at /mnt/<name> and the workspace is the cwd."""

    kind = "docker"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Path]]] = []

    def run(self, cmd: str, **kw: Any) -> ShellResult:
        self.calls.append((cmd, dict(kw.get("ro_mounts") or {})))
        return ShellResult(exit_code=0, output="1 passed in 0.01s", timed_out=False)

    def mount_path(self, name: str) -> str:
        return f"/mnt/{name}"

    def close(self) -> None:
        return None


def test_sandboxed_pytest_argv_has_no_host_paths(settings: Settings, tmp_path: Path) -> None:
    co = Company(settings)
    sb = DockerLikeSandbox()
    hdir = tmp_path / "hidden"
    hdir.mkdir()
    r = run_tests(co.ws, "python -m pytest -q", "tests", timeout_s=5, output_cap=1000,
                  sandbox=sb)
    r2 = run_tests(co.ws, "python -m pytest -q", "", timeout_s=5, output_cap=1000,
                   sandbox=sb, ro_mounts={"hidden": hdir}, mounted_target="hidden")
    assert r.ok and r2.ok
    (cmd1, m1), (cmd2, m2) = sb.calls
    for cmd in (cmd1, cmd2):
        assert "-c /mnt/pytest_ini/pytest.ini" in cmd and "--rootdir ." in cmd
        assert str(co.ws.root) not in cmd and str(co.ws.root.resolve()) not in cmd
        assert str(tmp_path) not in cmd and str(Path.home()) not in cmd
        assert ":\\" not in cmd and "\\" not in cmd
    assert cmd1.endswith(" tests") and cmd2.endswith(" /mnt/hidden")
    assert m1["pytest_ini"].joinpath("pytest.ini").is_file() and m2["hidden"] == hdir
    with pytest.raises(ValueError):
        run_tests(co.ws, "python -m pytest", "", timeout_s=5, output_cap=10, sandbox=sb,
                  mounted_target="nope")


def test_unsandboxed_run_tests_unchanged(settings: Settings) -> None:
    from aicorp.tools.test_runner import build_test_command, isolated_ini
    co = Company(settings)
    cmd = build_test_command(co.ws, "python -m pytest -q", "tests")
    assert str(isolated_ini()) in cmd and str(co.ws.root.resolve()) in cmd
    assert cmd.endswith(" tests")


# ---- rubric tester (content domain) -----------------------------------------------------------


RUBRIC = ["Three scripts", "Posting schedule", "Hooks in first 3 seconds"]


def _content_co(settings: Settings, *tester: Any, rubric: list[str] | None = None) -> Company:
    co = Company(settings, FakeLLM({"tester": list(tester)}))
    co.store.save_template("content_test", "name: content_test\ndomain: content\n",
                           run_id=co.run.id, actor_id="owner")
    co.store.set_run_template(co.run.id, "content_test", actor_id="owner", reason="test")
    p: OrgProposal = proposal().model_copy(update={"rubric": RUBRIC if rubric is None else rubric})
    co.store.approve_org(co.run.id, p, actor_id="owner")
    co.ws.write_text("plan.md", "# Scripts\n1. a\n2. b\n3. c\n")
    prepare_tests(co.services, co.run.id)  # freezes domain "content" (no LLM call)
    return co


def _scores(*s: int) -> AIMessage:
    return tool_call("submit_scores", {"scores": [{"item": i + 1, "score": v}
                                                  for i, v in enumerate(s)]})


def test_content_prepare_writes_nothing(settings: Settings) -> None:
    co = _content_co(settings)
    prepare_tests(co.services, co.run.id)
    p = _prepared(co)
    assert p == {"kind": "rubric", "visible": [], "hidden_count": 0, "rubric_size": 3,
                 "domain": "content", "template": "content_test", "hidden_isolated": False}
    assert not co.services.llm.calls  # type: ignore[attr-defined]


def test_rubric_pass(settings: Settings) -> None:
    co = _content_co(settings, _scores(4, 3, 5))
    v = run_tester(co.services, co.run.id)
    assert v.kind == "rubric" and v.passed and v.exit_code == 0 and v.review_passed
    assert v.scores == {"Three scripts": 4, "Posting schedule": 3,
                        "Hooks in first 3 seconds": 5}
    assert v.checks == {} and _verdict(co) == v
    name, messages, tools = co.services.llm.calls[-1]  # type: ignore[attr-defined]
    assert name == "tester" and [t["function"]["name"] for t in tools] == ["submit_scores"]
    assert "<<<UNTRUSTED workspace files>>>" in str(messages[1].content)
    assert "PASSED" in co.store.unread_memos(co.ceo.id)[0].subject


@pytest.mark.parametrize("scores,why", [
    ((5, 5, 2), "scored 2/5"),          # one item below 3
    ((3, 3, 4), "average"),             # every item >= 3 but average 3.33 < 3.5
    ((5, 5), "not scored"),             # missing item counts as 0
])
def test_rubric_fail(settings: Settings, scores: tuple[int, ...], why: str) -> None:
    co = _content_co(settings, _scores(*scores))
    v = run_tester(co.services, co.run.id)
    assert v.kind == "rubric" and not v.passed and v.exit_code == 1
    assert any(why in f for f in v.failures)


def test_rubric_without_submit_scores_fails(settings: Settings) -> None:
    co = _content_co(settings, text("Great work!"))
    v = run_tester(co.services, co.run.id)
    assert not v.passed and all(s == 0 for s in v.scores.values())


def test_rubric_rejects_out_of_range_scores(settings: Settings) -> None:
    co = _content_co(settings, tool_call("submit_scores", {"scores": [
        {"item": 1, "score": 9}, {"item": 2, "score": 5}, {"item": 3, "score": 5}]}))
    v = run_tester(co.services, co.run.id)
    assert not v.passed and any("invalid submit_scores" in f for f in v.failures)


def test_empty_rubric_fails_without_llm_call(settings: Settings) -> None:
    co = _content_co(settings, rubric=[])
    v = run_tester(co.services, co.run.id)
    assert not v.passed and v.kind == "rubric" and any("no rubric" in f for f in v.failures)
    assert not co.services.llm.calls  # type: ignore[attr-defined]


# ---- CEO cannot alter verdicts ---------------------------------------------------------------


def test_ceo_has_no_tool_that_can_alter_verdicts(settings: Settings) -> None:
    co = _co(settings)
    v = run_tester(co.services, co.run.id)
    ceo_tools = [s["function"]["name"] for s in co.services.tools.schemas_for(co.ceo)]
    assert set(ceo_tools) <= set(ROLE_TOOLS["ceo"])
    private = {"submit_review", "write_acceptance_tests", "submit_scores"}
    for name in private | {"edit_verdict", "delete_event"}:
        res = co.call("ceo", name, {"passed": True})
        assert not res.ok
    # Writing a fake verdict into the workspace changes nothing in the event log.
    co.call("ceo", "write_file", {"path": "verdict.json", "content": '{"passed": false}'})
    ev = co.events(EventType.TEST_VERDICT)
    assert len(ev) == 1 and Verdict.model_validate(ev[0].payload) == v
    assert ev[0].actor_id == co.tester.id
    assert not set(tester_mod.__dict__).intersection({"edit_verdict"})


def test_prepare_without_tester_budget_continues(settings: Settings) -> None:
    from aicorp.errors import TurnAborted

    co = _co(settings, prepare=[_write_tests({"test_a.py": GOOD_ACC})])

    def refuse(*a: Any, **k: Any) -> Any:
        raise TurnAborted("agent_budget_exceeded")

    import aicorp.roles.tester as t
    orig = t.governed_call
    t.governed_call = refuse  # type: ignore[assignment]
    try:
        prepare_tests(co.services, co.run.id)
    finally:
        t.governed_call = orig  # type: ignore[assignment]
    p = _prepared(co)
    assert p["skipped"] == "agent_budget_exceeded" and p["visible"] == []
    assert p["hidden_count"] == 0
