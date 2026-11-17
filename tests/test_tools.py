"""S4 tool layer tests: registry behaviour, workspace tools, memos, shell, run_tests."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from aicorp.config import Settings
from aicorp.errors import Halted
from aicorp.models.events import EventType
from aicorp.models.org import AgentSpec, OrgProposal, RoleProposal
from aicorp.models.run import Run
from aicorp.roles.ceo import ceo_agent_spec, team_agent_specs
from aicorp.roles.ceo import tester_agent_spec as make_tester_spec
from aicorp.services import Services
from aicorp.tools.base import ToolContext
from aicorp.tools.registry import build_registry
from aicorp.tools.shell import run_command
from aicorp.workspace.manager import WorkspaceManager
from tests.fakes import FakeLLM, FlatLedger, InMemoryStore, MemKillSwitch, PassGate

PASSING_TEST = "def test_ok():\n    assert 1 + 1 == 2\n"
FAILING_TEST = "def test_bad():\n    assert 1 + 1 == 3\n"


def make_services(settings: Settings, llm: FakeLLM | None = None) -> Services:
    store = InMemoryStore()
    ledger = FlatLedger(store, settings)
    return Services(
        settings=settings, store=store, ledger=ledger, gate=PassGate(store, ledger),
        killswitch=MemKillSwitch(store), llm=llm or FakeLLM(), tools=build_registry(),
        workspaces=WorkspaceManager(settings),
    )


def proposal() -> OrgProposal:
    return OrgProposal(
        roles=[
            RoleProposal(name="planner", role="planner", system_prompt="plan",
                         tools=["send_memo", "read_file", "write_file", "list_files"], budget_usd=0.1),
            RoleProposal(name="builder", role="builder", system_prompt="build",
                         tools=["send_memo", "read_file", "write_file", "list_files",
                                "run_shell", "run_tests"], budget_usd=0.2),
        ],
        spec="Add two numbers.", acceptance_criteria=["add(1, 2) == 3"],
    )


class Company:
    """A started, approved run with CEO, planner, builder and tester and a workspace."""

    def __init__(self, settings: Settings, llm: FakeLLM | None = None) -> None:
        self.services = make_services(settings, llm)
        self.store: InMemoryStore = self.services.store  # type: ignore[assignment]
        self.run = self.store.create_run(Run(goal="g", company_budget_usd=settings.limits.company_budget_usd))
        self.ws = self.services.workspaces.create(self.run.id)
        self.ceo = self.store.add_agent(ceo_agent_spec(self.run.id, settings), actor_id="system")
        self.tester = self.store.add_agent(make_tester_spec(self.run.id, settings), actor_id="system")
        self.store.approve_org(self.run.id, proposal(), actor_id="owner")
        for spec in team_agent_specs(self.run.id, proposal(), self.ceo, settings):
            self.store.add_agent(spec, actor_id="system")

    def agent(self, name: str) -> AgentSpec:
        a = self.store.get_agent_by_name(self.run.id, name)
        assert a is not None
        return a

    def call(self, name: str, tool: str, args: dict):  # noqa: ANN201
        ctx = ToolContext(services=self.services, run_id=self.run.id, agent=self.agent(name))
        return self.services.tools.execute(ctx, tool, args)

    def events(self, *types: EventType):  # noqa: ANN201
        return self.store.events.query(self.run.id, types=list(types) or None)


@pytest.fixture
def co(settings: Settings) -> Company:
    return Company(settings)


# ---- registry ------------------------------------------------------------------------


def test_schemas_follow_allowlist(co: Company) -> None:
    names = [s["function"]["name"] for s in co.services.tools.schemas_for(co.agent("tester"))]
    assert names == ["read_file", "list_files", "run_tests"]


def test_allowlist_denial_emits_tool_denied(co: Company) -> None:
    res = co.call("tester", "write_file", {"path": "x.py", "content": "hack"})
    assert not res.ok and "allowlist" in res.output
    denied = co.events(EventType.TOOL_DENIED)
    assert denied and denied[-1].payload["tool"] == "write_file"
    assert not (co.ws.root / "x.py").exists()
    assert not co.events(EventType.TOOL_CALL)


def test_unknown_tool_denied(co: Company) -> None:
    res = co.call("builder", "hire", {})
    assert not res.ok
    assert co.events(EventType.TOOL_DENIED)[-1].payload["tool"] == "hire"


def test_invalid_args_denied(co: Company) -> None:
    res = co.call("builder", "write_file", {"path": "a.py"})
    assert not res.ok and "invalid arguments" in res.output
    assert co.events(EventType.TOOL_DENIED)
    res = co.call("builder", "send_memo", {"to": "planner", "kind": "gossip", "subject": "s", "body": "b"})
    assert not res.ok and "invalid arguments" in res.output


@pytest.mark.parametrize("path", ["../escape.txt", "..\\escape.txt", "a/../../x", "/etc/passwd",
                                  "C:/Windows/win.ini", ".git/config"])
def test_traversal_via_tools_denied(co: Company, path: str) -> None:
    res = co.call("builder", "write_file", {"path": path, "content": "x"})
    assert not res.ok and res.output.startswith("denied:")
    res = co.call("builder", "read_file", {"path": path})
    assert not res.ok
    assert len(co.events(EventType.TOOL_DENIED)) == 2
    assert not co.events(EventType.ARTIFACT_WRITTEN)


def test_handler_error_emits_failed_tool_call(co: Company) -> None:
    res = co.call("builder", "read_file", {"path": "missing.py"})
    assert not res.ok and res.output.startswith("error:")
    ev = co.events(EventType.TOOL_CALL)[-1]
    assert ev.payload["ok"] is False and "missing.py" in ev.payload["error"]


def test_killed_run_stops_tool_execution(co: Company) -> None:
    co.services.killswitch.engage(co.run.id, reason="test")
    with pytest.raises(Halted):
        co.call("builder", "write_file", {"path": "a.py", "content": "x"})
    with pytest.raises(Halted):
        co.call("tester", "write_file", {"path": "a.py", "content": "x"})  # gate before allowlist
    assert not (co.ws.root / "a.py").exists()
    assert not co.events(EventType.TOOL_CALL, EventType.TOOL_DENIED, EventType.ARTIFACT_WRITTEN)


# ---- workspace tools -----------------------------------------------------------------


def test_write_file_records_artifact(co: Company) -> None:
    res = co.call("builder", "write_file", {"path": "src\\app.py", "content": "print('hi')\n"})
    assert res.ok
    arts = co.store.list_artifacts(co.run.id)
    assert len(arts) == 1 and arts[0].path == "src/app.py"
    assert arts[0].id in res.output and "src/app.py" in res.output
    assert arts[0].author_id == co.agent("builder").id
    ev = co.events(EventType.ARTIFACT_WRITTEN)
    assert ev[-1].payload["artifact_id"] == arts[0].id
    assert co.events(EventType.TOOL_CALL)[-1].payload["ok"] is True
    assert (co.ws.root / "src" / "app.py").read_text() == "print('hi')\n"


def test_read_and_list_files(co: Company) -> None:
    co.call("builder", "write_file", {"path": "b.py", "content": "B"})
    co.call("builder", "write_file", {"path": "a/x.py", "content": "X"})
    assert co.call("tester", "read_file", {"path": "a/x.py"}).output == "X"
    assert co.call("tester", "list_files", {}).output == "a/x.py\nb.py"


# ---- memos ---------------------------------------------------------------------------


def test_send_memo_by_name(co: Company) -> None:
    # V2: path refs must exist and are resolved to the latest artifact id for that path.
    assert co.call("planner", "write_file", {"path": "PLAN.md", "content": "plan"}).ok
    art = [a for a in co.store.list_artifacts(co.run.id) if a.path == "PLAN.md"][-1]
    res = co.call("planner", "send_memo", {"to": "builder", "kind": "task", "subject": "Build",
                                           "body": "See PLAN.md", "artifact_refs": ["PLAN.md"]})
    assert res.ok
    memos = co.store.unread_memos(co.agent("builder").id)
    assert len(memos) == 1 and memos[0].from_id == co.agent("planner").id
    assert memos[0].artifact_refs == [art.id]
    assert co.events(EventType.MEMO_SENT)


@pytest.mark.parametrize("to", ["tester", "nobody", "planner"])
def test_memo_to_tester_unknown_or_self_denied(co: Company, to: str) -> None:
    res = co.call("planner", "send_memo", {"to": to, "kind": "status", "subject": "s", "body": "b"})
    assert not res.ok
    assert co.events(EventType.TOOL_DENIED)
    assert not co.store.list_memos(co.run.id)


def test_memo_rate_limit(settings: Settings) -> None:
    settings.max_memos_per_turn = 2
    co = Company(settings)
    args = {"to": "builder", "kind": "status", "subject": "s", "body": "b"}
    assert co.call("planner", "send_memo", args).ok
    assert co.call("planner", "send_memo", args).ok
    res = co.call("planner", "send_memo", args)
    assert not res.ok and "limit" in res.output
    assert len(co.store.list_memos(co.run.id)) == 2
    time.sleep(0.05)
    co.store.touch_agent(co.agent("planner").id)  # a new turn starts the count again
    assert co.call("planner", "send_memo", args).ok


def test_declare_done(co: Company) -> None:
    assert co.call("ceo", "declare_done", {"summary": "all done"}).ok
    assert co.store.get_run(co.run.id).done_declared
    assert co.events(EventType.RUN_DONE_DECLARED)
    assert not co.call("builder", "declare_done", {"summary": "x"}).ok


# ---- shell ---------------------------------------------------------------------------


def test_run_shell_output_and_exit_code(co: Company) -> None:
    res = co.call("builder", "run_shell", {"cmd": "python -c \"print('hello'); raise SystemExit(3)\""})
    assert res.ok
    assert res.output.startswith("exit_code=3") and "hello" in res.output


def test_run_shell_timeout_is_capped_by_settings(settings: Settings) -> None:
    settings.shell_timeout_s = 1
    co = Company(settings)
    start = time.monotonic()
    res = co.call("builder", "run_shell", {"cmd": "python -c \"import time; time.sleep(30)\"", "timeout": 60})
    assert time.monotonic() - start < 15
    assert "timed out" in res.output


def test_shell_timeout_kills_process_tree(tmp_path: Path) -> None:
    marker = tmp_path / "marker.txt"
    script = tmp_path / "spawn.py"
    script.write_text(
        "import subprocess, sys, time\n"
        f"marker = {str(marker)!r}\n"
        "child = 'import sys, time; time.sleep(3); open(sys.argv[1], \"w\").write(\"x\")'\n"
        "subprocess.Popen([sys.executable, '-c', child, marker])\n"
        "time.sleep(30)\n"
    )
    start = time.monotonic()
    r = run_command(f'"{sys.executable}" "{script}"', tmp_path, timeout_s=1, output_cap=1000)
    assert r.timed_out and r.exit_code == -1
    assert time.monotonic() - start < 15
    time.sleep(4)
    assert not marker.exists(), "grandchild survived the timeout kill"


def test_shell_output_capped_from_tail(tmp_path: Path) -> None:
    r = run_command("python -c \"print('a' * 5000 + 'END')\"", tmp_path, timeout_s=30, output_cap=100)
    assert r.exit_code == 0 and "truncated" in r.output and r.output.rstrip().endswith("END")


def test_shell_env_has_no_bytecode_and_venv_python(tmp_path: Path) -> None:
    r = run_command("python -c \"import os, sys; print(os.environ['PYTHONDONTWRITEBYTECODE']); "
                    "print(sys.executable)\"", tmp_path, timeout_s=30, output_cap=1000)
    lines = r.output.split()
    assert lines[0] == "1"
    assert Path(lines[1]).parent == Path(sys.executable).parent


# ---- run_tests -----------------------------------------------------------------------


def test_run_tests_real_exit_codes(co: Company) -> None:
    co.call("builder", "write_file", {"path": "tests/test_ok.py", "content": PASSING_TEST})
    res = co.call("builder", "run_tests", {})
    assert res.ok and res.output.startswith("exit_code=0"), res.output
    co.call("builder", "write_file", {"path": "tests/test_bad.py", "content": FAILING_TEST})
    res = co.call("builder", "run_tests", {})
    assert res.output.startswith("exit_code=1"), res.output
    res = co.call("builder", "run_tests", {"target": "tests/test_ok.py"})
    assert res.output.startswith("exit_code=0"), res.output
    res = co.call("builder", "run_tests", {"target": "tests/test_bad.py::test_bad"})
    assert res.output.startswith("exit_code=1"), res.output


@pytest.mark.parametrize("target", ["x & echo hi > pwned.txt", "a.py; rm -rf .", "../outside.py",
                                    "-p evil", "-pevil", "./-pevil"])
def test_run_tests_target_injection_denied(co: Company, target: str) -> None:
    res = co.call("tester", "run_tests", {"target": target})
    assert not res.ok and res.output.startswith("denied:")
    assert not (co.ws.root / "pwned.txt").exists()


# ---- V3 integration: run_tests tool.call carries tests_ok / exit_code -------------------


def test_run_tests_tool_call_payload_has_tests_ok_and_exit_code(co: Company) -> None:
    # A long pytest output pushes "tests_ok=yes" past the 500-char preview.
    many = "".join(f"def test_{i}():\n    assert True\n" for i in range(120))
    co.call("builder", "write_file", {"path": "tests/test_many.py", "content": many})
    res = co.call("builder", "run_tests", {"target": "tests/test_many.py"})
    assert res.ok and res.output.startswith("exit_code=0"), res.output
    call = [e for e in co.events(EventType.TOOL_CALL) if e.payload.get("tool") == "run_tests"][-1]
    assert call.payload["tests_ok"] is True and call.payload["exit_code"] == 0
    co.call("builder", "write_file", {"path": "tests/test_bad.py", "content": FAILING_TEST})
    co.call("builder", "run_tests", {"target": "tests/test_bad.py"})
    call = [e for e in co.events(EventType.TOOL_CALL) if e.payload.get("tool") == "run_tests"][-1]
    assert call.payload["tests_ok"] is False and call.payload["exit_code"] == 1


def test_test_result_fields_parsing() -> None:
    from aicorp.tools.registry import test_result_fields

    out = "exit_code=0\ntests_ok=yes\n2 passed\ntests_ok=no\nchanged: a.py"
    assert test_result_fields(out) == {"tests_ok": False, "exit_code": 0}
    assert test_result_fields("exit_code=-9 (killed by kill switch)\n") == {"exit_code": -9}
    assert test_result_fields("nothing") == {}
    assert test_result_fields(None) == {}


def test_other_tools_have_no_tests_ok_field(co: Company) -> None:
    co.call("builder", "run_shell", {"cmd": "python -c \"print('tests_ok=yes')\""})
    call = [e for e in co.events(EventType.TOOL_CALL) if e.payload.get("tool") == "run_shell"][-1]
    assert "tests_ok" not in call.payload
