"""Builders on the ChatGPT plan as Codex sessions (runtime/codex_builder.py). No real
`codex` runs: a fake runner returns recorded `codex exec --json` streams."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from aicorp import codex_cli
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.run import Run
from aicorp.runtime import codex_builder as cxb
from aicorp.runtime.claude_plan_llm import ClaudePlanUsageLimit
from aicorp.runtime.llm import LLMTimeoutError
from aicorp.services import build_services
from tests.test_llm_router import SMALL_TRIAGE, _agent, _Scripted, _settings

MODEL = "chatgpt:gpt-x"


def _jsonl(*events: dict[str, Any]) -> str:
    return "\n".join(json.dumps(e) for e in events) + "\n"


def _ok(text: str = "Built.\nSTATUS: DONE", thread: str = "t-1") -> str:
    return _jsonl(
        {"type": "thread.started", "thread_id": thread},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "i1", "type": "command_execution",
                                            "command": "npm test"}},
        {"type": "item.completed", "item": {"id": "i2", "type": "agent_message", "text": text}},
        {"type": "turn.completed", "usage": {"input_tokens": 51_000,
                                             "cached_input_tokens": 50_000,
                                             "output_tokens": 2000}})


class _Proc:
    def __init__(self, stdout: str, code: int = 0, stderr: str = "") -> None:
        self.stdout, self.stderr, self.returncode = stdout, stderr, code


def _runner(calls: list[dict[str, Any]], *outs: _Proc) -> Any:
    queue = list(outs)

    def run(cmd: list[str], **kw: Any) -> _Proc:
        calls.append({"cmd": cmd, **kw})
        return queue.pop(0) if len(queue) > 1 else queue[0]
    return run


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: str = "medium") -> Any:
    monkeypatch.setattr(codex_cli, "cli_path", lambda: "codex")
    svc = build_services(_settings(tmp_path), llm=_Scripted())
    run = svc.store.create_run(Run(goal="g", template="code_company", company_budget_usd=20))
    svc.workspaces.create(run.id)
    ceo = _agent(svc, run, model="t:top", role="ceo")
    builder = _agent(svc, run, model=MODEL, reports_to=ceo.id)
    svc.store.events.emit(run.id, EventType.RUN_TRIAGED, "system",
                          payload={**SMALL_TRIAGE, "size": size})
    return svc, run, ceo, builder


def test_codex_builder_turn_is_a_fenced_session(tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-" + "z" * 40)  # must not reach codex
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []
    inbox = [Memo(run_id=run.id, kind="task", from_id=ceo.id, to_id=builder.id,
                  subject="Build", body="Make the todo app")]
    steps, outcome = cxb.run_builder_turn(svc, run.id, builder, inbox, MODEL,
                                          runner=_runner(calls, _Proc(_ok())))
    assert outcome == "codex: done" and steps == 2
    cmd = calls[0]["cmd"]
    root = str(svc.workspaces.get(run.id).root)
    assert cmd[:3] == ["codex", "exec", "--json"] and cmd[-1] == "-"
    assert cmd[cmd.index("-m") + 1] == "gpt-x" and cmd[cmd.index("-C") + 1] == root
    assert cmd[cmd.index("--sandbox") + 1] == "workspace-write"
    assert cmd[cmd.index("-a") + 1] == "never"
    for flag in ("--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
                 "sandbox_workspace_write.network_access=true"):
        assert flag in cmd
    assert "resume" not in cmd
    assert "Make the todo app" in calls[0]["input"] and calls[0]["cwd"] == root
    env = calls[0]["env"]
    assert "OPENAI_API_KEY" not in env and "CODEX_API_KEY" not in env
    evt = svc.store.events.query(run.id, types=[EventType.LLM_CALL])[-1]
    assert evt.payload["kind"] == "codex"
    assert (evt.tokens_in, evt.tokens_out) == (6000, 2000)
    assert svc.store.events.query(run.id, types=[EventType.BUILDER_SESSION])
    memo = next(m for m in svc.store.list_memos(run.id) if m.from_id == builder.id)
    assert memo.to_id == ceo.id and "work finished" in memo.subject


def test_next_turn_resumes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []
    run_ = _runner(calls, _Proc(_ok()))
    cxb.run_builder_turn(svc, run.id, builder, [], MODEL, runner=run_)
    cxb.run_builder_turn(svc, run.id, builder, [], MODEL, runner=run_)
    second = calls[1]["cmd"]
    i = second.index("resume")
    assert second[i + 1] == "t-1" and second[-1] == "-" and second.index("-m") < i


def test_lost_session_starts_fresh_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []
    cxb.run_builder_turn(svc, run.id, builder, [], MODEL, runner=_runner(calls, _Proc(_ok())))
    lost = _Proc(_jsonl({"type": "error", "message": "session t-1 not found"}), code=1)
    cxb.run_builder_turn(svc, run.id, builder, [], MODEL,
                         runner=_runner(calls, lost, _Proc(_ok(thread="t-2"))))
    assert "resume" in calls[1]["cmd"] and "resume" not in calls[2]["cmd"]
    calls.clear()
    cxb.run_builder_turn(svc, run.id, builder, [], MODEL, runner=_runner(calls, _Proc(_ok())))
    assert calls[0]["cmd"][calls[0]["cmd"].index("resume") + 1] == "t-2"


def test_not_signed_in_is_a_clear_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch)
    out = _Proc(_jsonl({"type": "thread.started", "thread_id": "t-1"},
                       {"type": "turn.failed", "error": {"message": "401 Unauthorized"}}), code=1)
    with pytest.raises(cxb.CodexNotSignedIn) as err:
        cxb.run_builder_turn(svc, run.id, builder, [], MODEL, runner=_runner([], out))
    assert "codex login" in str(err.value)
    assert svc.ledger.agent_reserved(builder.id) == 0


def test_usage_limit_maps_to_the_plan_limit_error(tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch)
    out = _Proc(_jsonl({"type": "turn.failed",
                        "error": {"message": "You've hit your usage limit."}}), code=1)
    with pytest.raises(ClaudePlanUsageLimit):
        cxb.run_builder_turn(svc, run.id, builder, [], MODEL, runner=_runner([], out))


def test_garbage_output_is_not_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch)
    with pytest.raises(Exception) as err:
        cxb.run_builder_turn(svc, run.id, builder, [], MODEL,
                             runner=_runner([], _Proc("panic\n", code=101, stderr="boom")))
    assert not isinstance(err.value, AssertionError)
    assert not [m for m in svc.store.list_memos(run.id) if m.from_id == builder.id]
    assert not svc.store.get_run(run.id).done_declared


def test_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch)

    def slow(cmd: list[str], **kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd, 1)
    with pytest.raises(LLMTimeoutError):
        cxb.run_builder_turn(svc, run.id, builder, [], MODEL, runner=slow)
    assert svc.ledger.agent_reserved(builder.id) == 0


def test_missing_cli_on_plan_seat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(codex_cli, "cli_path", lambda: None)
    with pytest.raises(cxb.CodexNotSignedIn) as err:
        cxb.run_builder_turn(svc, run.id, builder, [], MODEL, runner=_runner([], _Proc(_ok())))
    assert codex_cli.INSTALL_URL in str(err.value) and "codex login" in str(err.value)


def test_status_reads_login_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_cli, "cli_path", lambda: "codex")
    seen: list[list[str]] = []

    def fake(code: int, out: str) -> Any:
        def run(cmd: list[str], **kw: Any) -> _Proc:
            seen.append(cmd)
            return _Proc(out, code=code)
        return run
    monkeypatch.setattr(codex_cli.subprocess, "run", fake(0, "Logged in using ChatGPT\n"))
    st = codex_cli.status(refresh=True)
    assert st["installed"] and st["signed_in"] and st["mode"] == "chatgpt"
    assert st["login_command"] == "codex login" and seen[-1][1:] == ["login", "status"]
    monkeypatch.setattr(codex_cli.subprocess, "run", fake(1, "Not logged in\n"))
    assert codex_cli.status(refresh=True)["signed_in"] is False
    monkeypatch.setattr(codex_cli, "cli_path", lambda: None)
    assert codex_cli.status(refresh=True)["installed"] is False


def test_applies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch)
    planner = _agent(svc, run, model=MODEL, role="planner")
    assert cxb.applies(svc, builder, MODEL)
    assert not cxb.applies(svc, planner, MODEL)
    assert not cxb.applies(svc, builder, "t:mid")
    svc.settings.builder_engine = "classic"
    assert not cxb.applies(svc, builder, MODEL)
    svc.settings.builder_engine = "agentic"
    assert cxb.applies(svc, builder, MODEL)
