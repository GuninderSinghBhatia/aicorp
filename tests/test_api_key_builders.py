"""Builders on API-key models: anthropic: -> Claude Code with the Console key, openai: ->
Codex with the OpenAI key; the key reaches only that one process's environment."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aicorp import claude_plan, codex_cli, credentials, openai_credentials
from aicorp.models.events import EventType
from aicorp.models.run import Run
from aicorp.runtime import agent_turn
from aicorp.runtime import claude_code_builder as ccb
from aicorp.runtime import codex_builder as cxb
from aicorp.services import build_services
from tests.test_codex_builder import _ok, _Proc
from tests.test_codex_builder import _runner as codex_runner
from tests.test_llm_router import SMALL_TRIAGE, _agent, _Scripted, _settings
from tests.test_llm_router import _runner as claude_runner

ANT_KEY = "sk-ant-api03-" + "A" * 80 + "wxyz"
OAI_KEY = "sk-proj-" + "q" * 40 + "wxyz"
KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY")
SONNET = "anthropic:claude-sonnet-5-5"


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str) -> Any:
    monkeypatch.setattr(claude_plan, "cli_path", lambda: "claude")
    monkeypatch.setattr(codex_cli, "cli_path", lambda: "codex")
    s = _settings(tmp_path)
    credentials.save_key(s.home, ANT_KEY)
    openai_credentials.save_key(s.home, OAI_KEY)
    svc = build_services(s, llm=_Scripted())
    run = svc.store.create_run(Run(goal="g", template="code_company", company_budget_usd=20))
    svc.workspaces.create(run.id)
    ceo = _agent(svc, run, model="t:top", role="ceo")
    builder = _agent(svc, run, model=model, reports_to=ceo.id)
    svc.store.events.emit(run.id, EventType.RUN_TRIAGED, "system",
                          payload={**SMALL_TRIAGE, "size": "medium"})
    return svc, run, ceo, builder


def _leaks(svc: Any, run_id: str, key: str) -> bool:
    events = json.dumps([e.payload for e in svc.store.events.query(run_id)])
    memos = json.dumps([m.body + m.subject for m in svc.store.list_memos(run_id)])
    return key in events or key in memos


def test_anthropic_builder_runs_claude_code_with_the_key(tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch, SONNET)
    assert ccb.applies(svc, builder, SONNET)
    calls: list[dict[str, Any]] = []
    ccb.run_builder_turn(svc, run.id, builder, [], SONNET, runner=claude_runner(calls))
    c = calls[0]
    assert c["env"]["ANTHROPIC_API_KEY"] == ANT_KEY
    assert "OPENAI_API_KEY" not in c["env"] and "CODEX_API_KEY" not in c["env"]
    assert c["cmd"][c["cmd"].index("--model") + 1] == "claude-sonnet-5-5"
    assert ANT_KEY not in json.dumps(c["cmd"]) and ANT_KEY not in c["input"]
    assert not _leaks(svc, run.id, ANT_KEY)


def test_anthropic_builder_falls_back_without_cli(tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch, SONNET)
    monkeypatch.setattr(claude_plan, "cli_path", lambda: None)
    assert not ccb.applies(svc, builder, SONNET)


def test_profile_only_credential_falls_back(tmp_path: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch, SONNET)
    monkeypatch.setattr(credentials, "resolve_api_key", lambda home: (None, "profile"))
    assert ccb.api_key_for(svc, SONNET) is None
    assert not ccb.applies(svc, builder, SONNET)


def test_openai_builder_runs_codex_with_the_key(tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch, "openai:gpt-x")
    assert cxb.applies(svc, builder, "openai:gpt-x")
    calls: list[dict[str, Any]] = []
    cxb.run_builder_turn(svc, run.id, builder, [], "openai:gpt-x",
                         runner=codex_runner(calls, _Proc(_ok())))
    c = calls[0]
    assert c["env"]["CODEX_API_KEY"] == OAI_KEY and "OPENAI_API_KEY" not in c["env"]
    assert "ANTHROPIC_API_KEY" not in c["env"]
    assert c["cmd"][c["cmd"].index("-m") + 1] == "gpt-x"
    assert OAI_KEY not in json.dumps(c["cmd"]) and OAI_KEY not in c["input"]
    assert not _leaks(svc, run.id, OAI_KEY)


def test_openai_builder_without_key_or_cli_falls_back(tmp_path: Path,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch, "openai:gpt-x")
    monkeypatch.setattr(codex_cli, "cli_path", lambda: None)
    assert not cxb.applies(svc, builder, "openai:gpt-x")
    monkeypatch.setattr(codex_cli, "cli_path", lambda: "codex")
    openai_credentials.clear_key(svc.settings.home)
    assert not cxb.applies(svc, builder, "openai:gpt-x")


@pytest.mark.parametrize("model", ["claude-plan:claude-sonnet-5-5", "chatgpt:gpt-x"])
def test_plan_builders_never_get_a_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                       model: str) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    monkeypatch.setenv("OPENAI_API_KEY", OAI_KEY)
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch, model)
    calls: list[dict[str, Any]] = []
    if model.startswith("chatgpt:"):
        cxb.run_builder_turn(svc, run.id, builder, [], model,
                             runner=codex_runner(calls, _Proc(_ok())))
    else:
        ccb.run_builder_turn(svc, run.id, builder, [], model, runner=claude_runner(calls))
    assert not [v for v in KEY_VARS if v in calls[0]["env"]]


def test_key_echoed_by_the_cli_is_redacted(tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch, "openai:gpt-x")
    echo = _Proc(_ok(f"My env had CODEX_API_KEY={OAI_KEY}\nSTATUS: DONE"))
    cxb.run_builder_turn(svc, run.id, builder, [], "openai:gpt-x",
                         runner=codex_runner([], echo))
    assert not _leaks(svc, run.id, OAI_KEY)


def test_agent_turn_picks_the_builder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _setup(tmp_path, monkeypatch, "chatgpt:gpt-x")
    planner = _agent(svc, run, model="chatgpt:gpt-x", role="planner")
    assert agent_turn.pick_builder(svc, builder, "chatgpt:gpt-x") is cxb
    assert agent_turn.pick_builder(svc, builder, "openai:gpt-x") is cxb
    assert agent_turn.pick_builder(svc, builder, "claude-plan:claude-sonnet-5-5") is ccb
    assert agent_turn.pick_builder(svc, builder, SONNET) is ccb
    assert agent_turn.pick_builder(svc, planner, "chatgpt:gpt-x") is None
    assert agent_turn.pick_builder(svc, builder, "t:mid") is None


def test_builders_are_told_the_tester_s_readme_rule_word_for_word() -> None:
    # The tester fails a code project whose README misses install steps, environment
    # variables (or "none") or the start command. Builders (Claude Code, and Codex, which
    # reuses the same rules) must get that exact rule up front, not a looser version.
    from aicorp.roles import report, tester
    from aicorp.runtime import claude_code_builder as ccb

    assert tester.README_CRITERION is report.README_CRITERION
    assert report.README_CRITERION in ccb.RULES
    assert "environment variables" in ccb.RULES


def test_every_seat_is_told_to_build_a_ui_for_a_goal_people_use() -> None:
    # A goal people use by hand (an app, game, tool) must come with a UI, not only a
    # library with green tests: the CEO plans it, builders build it, the tester checks it.
    from aicorp.roles import ceo, report, tester
    from aicorp.runtime import claude_code_builder as ccb

    assert report.UI_RULE in ccb.RULES
    plan_system = ceo.build_plan_messages(
        "Build a habit tracker app", ceo.load_template("code_company"))[0].content
    assert report.UI_RULE in plan_system
    assert "acceptance criterion is about it" in plan_system
    content = ceo.build_plan_messages("Make videos", {
        "name": "c", "domain": "content", "ceo": {"system_prompt": "CEO"},
        "roles": [{"name": "w", "role": "script_writer", "system_prompt": "write"}]})[0].content
    assert report.UI_RULE not in content

    seats = {r["role"]: r["system_prompt"] for r in ceo.load_template("code_company")["roles"]}
    assert "index.html" in seats["planner"] and "index.html" in seats["builder"]

    from types import SimpleNamespace

    prepare = tester._prepare_messages(
        SimpleNamespace(system_prompt="T"),
        SimpleNamespace(spec="s", acceptance_criteria=["a"], test_command="pytest"))[0].content
    assert "index.html" in prepare and "do not drive a browser" in prepare
    assert "UI_CRITERION" in open(tester.__file__, encoding="utf-8").read()
