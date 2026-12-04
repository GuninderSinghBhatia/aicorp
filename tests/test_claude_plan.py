"""Seats on the owner's Claude plan through the Claude Code CLI (personal use), against a fake
`subprocess.run`: no real CLI call is made."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from aicorp import account, claude_plan, credentials
from aicorp.config import Settings
from aicorp.models.org import AgentSpec
from aicorp.runtime.claude_plan_llm import (
    ClaudePlanFailed,
    ClaudePlanLLM,
    ClaudePlanNotSignedIn,
    ClaudePlanUsageLimit,
    reply_schema,
)
from aicorp.runtime.llm import LLMTimeoutError, make_llm

TOOL = {"type": "function", "function": {
    "name": "send_memo", "description": "send a memo",
    "parameters": {"type": "object", "properties": {"to": {"type": "string"}}, "required": ["to"]}}}


def _ok(structured: Any, **usage: int) -> dict[str, Any]:
    u = {"input_tokens": 10, "output_tokens": 20, "cache_creation_input_tokens": 100,
         "cache_read_input_tokens": 1000, **usage}
    return {"type": "result", "subtype": "success", "is_error": False, "usage": u,
            "result": json.dumps(structured), "structured_output": structured}


class FakeRun:
    """Stands in for subprocess.run; records each call and the system prompt file's text."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, cmd: list[str], **kw: Any) -> Any:
        prompt_file = cmd[cmd.index("--system-prompt-file") + 1]
        self.calls.append({"cmd": cmd, "system": Path(prompt_file).read_text(encoding="utf-8"),
                           **kw})
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, tuple):  # (returncode, stdout, stderr)
            return SimpleNamespace(returncode=reply[0], stdout=reply[1], stderr=reply[2])
        return SimpleNamespace(returncode=1 if reply.get("is_error") else 0,
                               stdout=json.dumps(reply), stderr="")


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(home=tmp_path)


def _agent(model: str = "claude-plan:claude-sonnet-5-5", role: str = "builder") -> AgentSpec:
    return AgentSpec(run_id="r1", name="bob", role=role, team="eng", parent_id=None,
                     reports_to="owner", system_prompt="", tools=["send_memo"], model=model,
                     budget_usd=1.0, depth=1)


def _llm(settings: Settings, run: FakeRun) -> ClaudePlanLLM:
    return ClaudePlanLLM(settings, runner=run, cli="claude", sleep=lambda _: None)


def test_a_turn_runs_claude_code_with_everything_of_its_own_turned_off(settings: Settings) -> None:
    run = FakeRun(_ok({"text": "hi", "tool_calls": []}))
    msgs = [SystemMessage("You are Bob."), HumanMessage("Build it.")]
    _llm(settings, run).call(_agent(), msgs, [TOOL])
    call = run.calls[0]
    cmd = call["cmd"]
    assert cmd[:4] == ["claude", "-p", "--output-format", "json"]
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5-5"
    assert cmd[cmd.index("--tools") + 1] == ""
    assert cmd[cmd.index("--setting-sources") + 1] == ""
    for flag in ("--strict-mcp-config", "--safe-mode", "--no-session-persistence",
                 "--disable-slash-commands"):
        assert flag in cmd
    assert cmd[cmd.index("--effort") + 1] == "low"  # builder seats use the default effort
    assert "You are Bob." in call["system"] and "### send_memo" in call["system"]
    assert "<user>\nBuild it.\n</user>" in call["input"]
    assert "You are Bob." not in call["input"]
    assert Path(call["cwd"]) == settings.home / "claude-plan"
    assert not list((settings.home / "claude-plan").glob("*.md"))  # prompt file removed


def test_the_cli_never_gets_an_api_key(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-secret")
    monkeypatch.setenv("CLAUDECODE", "1")
    run = FakeRun(_ok({"text": "", "tool_calls": []}))
    _llm(settings, run).call(_agent(), [HumanMessage("x")], [])
    env = run.calls[0]["env"]
    assert "ANTHROPIC_API_KEY" not in env and "CLAUDECODE" not in env


def test_tool_calls_come_back_to_aicorp_with_fresh_ids(settings: Settings) -> None:
    run = FakeRun(_ok({"text": "sending", "tool_calls": [
        {"name": "send_memo", "args": {"to": "ceo"}}, {"name": "rm_rf", "args": {}}]}))
    resp = _llm(settings, run).call(_agent(), [HumanMessage("x")], [TOOL])
    assert resp.message.content == "sending"
    assert [(c["name"], c["args"]) for c in resp.message.tool_calls] == [("send_memo", {"to": "ceo"})]
    assert resp.message.tool_calls[0]["id"].startswith("call_")
    # cache reads and writes count as input: governed_call prices all of it
    assert (resp.usage.tokens_in, resp.usage.tokens_out) == (1110, 20)
    assert resp.model == "claude-plan:claude-sonnet-5-5"


def test_history_with_tool_calls_and_results_is_replayed(settings: Settings) -> None:
    run = FakeRun(_ok({"text": "done", "tool_calls": []}))
    msgs = [HumanMessage("go"),
            AIMessage(content="", tool_calls=[{"name": "send_memo", "args": {"to": "ceo"}, "id": "c1"}]),
            ToolMessage("memo sent", tool_call_id="c1")]
    _llm(settings, run).call(_agent(), msgs, [TOOL])
    text = run.calls[0]["input"]
    assert '<tool_call id="c1" name="send_memo">{"to": "ceo"}</tool_call>' in text
    assert '<tool_result id="c1">\nmemo sent\n</tool_result>' in text


def test_schema_checks_each_tools_arguments_and_allows_none_without_tools() -> None:
    schema = reply_schema([TOOL])
    item = schema["properties"]["tool_calls"]["items"]["anyOf"][0]
    assert item["properties"]["name"] == {"const": "send_memo"}
    assert item["properties"]["args"]["required"] == ["to"]
    assert reply_schema([])["properties"]["tool_calls"]["maxItems"] == 0


def test_a_huge_tool_set_falls_back_to_a_short_schema() -> None:
    big = {"type": "function", "function": {"name": "big", "parameters": {
        "type": "object", "properties": {f"p{i}": {"type": "string", "description": "x" * 50}
                                         for i in range(400)}}}}
    calls = reply_schema([big])["properties"]["tool_calls"]
    assert calls["items"]["properties"]["name"]["enum"] == ["big"]


def test_no_structured_output_keeps_the_words(settings: Settings) -> None:
    data = {"type": "result", "subtype": "error_max_structured_output_retries",
            "is_error": False, "result": "I could not format that", "usage": {}}
    resp = _llm(settings, FakeRun(data)).call(_agent(), [HumanMessage("x")], [TOOL])
    assert resp.message.content == "I could not format that" and not resp.message.tool_calls


def test_not_signed_in_is_reported_plainly_and_not_retried(settings: Settings) -> None:
    data = {"type": "result", "is_error": True, "result": "Not logged in · Please run /login"}
    run = FakeRun(data, data)
    with pytest.raises(ClaudePlanNotSignedIn, match="claude auth login"):
        _llm(settings, run).call(_agent(), [HumanMessage("x")], [])
    assert len(run.calls) == 1


def test_usage_limit_is_not_retried(settings: Settings) -> None:
    data = {"type": "result", "is_error": True, "api_error_status": 429,
            "result": "Claude usage limit reached. Your limit will reset at 5pm"}
    run = FakeRun(data, data)
    with pytest.raises(ClaudePlanUsageLimit):
        _llm(settings, run).call(_agent(), [HumanMessage("x")], [])
    assert len(run.calls) == 1


def test_overloaded_is_retried(settings: Settings) -> None:
    bad = {"type": "result", "is_error": True, "api_error_status": 529, "result": "Overloaded"}
    run = FakeRun(bad, _ok({"text": "ok", "tool_calls": []}))
    resp = _llm(settings, run).call(_agent(), [HumanMessage("x")], [])
    assert resp.message.content == "ok" and len(run.calls) == 2


def test_a_hung_cli_times_out_and_is_retried(settings: Settings) -> None:
    import subprocess

    run = FakeRun(*[subprocess.TimeoutExpired("claude", 1)] * 3)
    with pytest.raises(LLMTimeoutError):
        _llm(settings, run).call(_agent(), [HumanMessage("x")], [])
    assert len(run.calls) == 3


def test_garbage_output_fails_without_echoing_secrets(settings: Settings) -> None:
    run = FakeRun((2, "", "boom sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"))
    with pytest.raises(ClaudePlanFailed) as exc:
        _llm(settings, run).call(_agent(), [HumanMessage("x")], [])
    assert "abcdefghijklmnop" not in str(exc.value)


def test_missing_cli_says_how_to_install(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_plan, "cli_path", lambda: None)
    llm = ClaudePlanLLM(settings, runner=FakeRun(), sleep=lambda _: None)
    with pytest.raises(ClaudePlanNotSignedIn, match="not installed"):
        llm.call(_agent(), [HumanMessage("x")], [])


def test_plan_models_show_the_api_price_of_the_same_model(settings: Settings) -> None:
    assert settings.price_for("claude-plan:claude-opus-5-5") == settings.price_for(
        "anthropic:claude-opus-5-5")
    assert settings.price_for("claude-plan:claude-unknown").input_per_mtok >= 15.0


def test_make_llm_routes_plan_models(settings: Settings) -> None:
    client = make_llm(settings)
    assert isinstance(client.route("claude-plan:claude-haiku-5-5"), ClaudePlanLLM)


# ---------------------------------------------------------------- account, guardrails


def _signed_in(monkeypatch: pytest.MonkeyPatch, signed_in: bool = True) -> None:
    monkeypatch.setattr(claude_plan, "status", lambda **_: {
        "installed": True, "signed_in": signed_in, "method": "claude.ai", "plan": "pro",
        "login_command": "claude auth login", "install_url": claude_plan.INSTALL_URL})


def test_describe_offers_plan_models_once_signed_in(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    _signed_in(monkeypatch, False)
    assert not [m for m in account.describe(settings)["models"] if m["provider"] == "claude_plan"]
    _signed_in(monkeypatch, True)
    out = account.describe(settings)
    assert out["claude_plan"]["plan"] == "pro" and "email" not in out["claude_plan"]
    ids = [m["id"] for m in out["models"] if m["provider"] == "claude_plan"]
    assert ids == list(claude_plan.PLAN_MODELS)


def test_status_never_passes_on_email_or_org(monkeypatch: pytest.MonkeyPatch) -> None:
    out = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "email": "me@example.com",
                      "orgId": "o1", "orgName": "Me", "subscriptionType": "max"})
    monkeypatch.setattr(claude_plan, "cli_path", lambda: "claude")
    monkeypatch.setattr(claude_plan.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout=out, stderr=""))
    st = claude_plan.status(refresh=True)
    claude_plan.forget_status()
    assert st["signed_in"] and st["plan"] == "max"
    assert "me@example.com" not in json.dumps(st) and "o1" not in json.dumps(st)


def test_seats_can_be_set_to_plan_models(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    _signed_in(monkeypatch)
    account.set_models(settings, {"default": "claude-plan:claude-haiku-5-5"}, None)
    assert settings.role_models["default"] == "claude-plan:claude-haiku-5-5"


def test_a_run_needs_claude_code_signed_in(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    settings.role_models = {"ceo": "claude-plan:claude-opus-5-5", "tester": "claude-plan:claude-opus-5-5",
                            "default": "claude-plan:claude-haiku-5-5"}
    _signed_in(monkeypatch, False)
    with pytest.raises(credentials.CredentialError, match="claude auth login"):
        account.require_runnable(settings, fake=False, bind_host="127.0.0.1")
    _signed_in(monkeypatch, True)
    account.require_runnable(settings, fake=False, bind_host="127.0.0.1")


def test_plan_seats_only_run_on_a_loopback_server(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    settings.role_models = {"ceo": "claude-plan:claude-opus-5-5", "tester": "claude-plan:claude-opus-5-5",
                            "default": "claude-plan:claude-haiku-5-5"}
    _signed_in(monkeypatch)
    for host in ("127.0.0.1", "localhost", "::1", "[::1]"):
        account.require_runnable(settings, fake=False, bind_host=host)
    for host in ("0.0.0.0", "192.168.1.5", "::"):
        with pytest.raises(credentials.CredentialError, match="your own use"):
            account.require_runnable(settings, fake=False, bind_host=host)
    account.require_runnable(settings, fake=True, bind_host="0.0.0.0")  # demo makes no calls


def test_queue_worker_refuses_parallel_plan_runs(settings: Settings) -> None:
    from aicorp.runtime.worker_cli import EXIT_USAGE, cmd_worker

    settings.role_models["default"] = "claude-plan:claude-haiku-5-5"
    args = argparse.Namespace(parallel=2, fake=False, once=True, demo="todo")
    assert cmd_worker(args, settings) == EXIT_USAGE


def test_plan_test_call_reports_the_api_equivalent_cost(settings: Settings) -> None:
    run = FakeRun(_ok({"text": "ready", "tool_calls": []}))
    out = account.test_claude_plan(settings, llm=_llm(settings, run))
    assert out["ok"] and out["reply"] == "ready" and out["api_equivalent_usd"] > 0
    assert run.calls[0]["cmd"][run.calls[0]["cmd"].index("--model") + 1] == "claude-haiku-5-5"
    bad = FakeRun({"type": "result", "is_error": True, "result": "Not logged in"})
    out = account.test_claude_plan(settings, llm=_llm(settings, bad))
    assert not out["ok"] and "claude auth login" in out["reason"]


def _refs(node: Any) -> list[str]:
    if isinstance(node, dict):
        own = [node["$ref"]] if isinstance(node.get("$ref"), str) else []
        return own + [r for v in node.values() for r in _refs(v)]
    if isinstance(node, list):
        return [r for v in node for r in _refs(v)]
    return []


def _resolve(root: dict[str, Any], ref: str) -> Any:
    assert ref.startswith("#/"), ref
    node: Any = root
    for part in ref[2:].split("/"):
        node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


def test_nested_models_in_tool_args_resolve_from_the_schema_root() -> None:
    # Claude Code rejected the CEO's turn: "can't resolve reference #/$defs/RoleProposal".
    from aicorp.roles.ceo import propose_org_tool_schema

    schema = reply_schema([propose_org_tool_schema(), TOOL])
    refs = _refs(schema)
    assert refs, "the org proposal has nested models"
    for ref in refs:
        assert isinstance(_resolve(schema, ref), dict), ref
    assert '"$defs":' not in json.dumps(schema["properties"])  # only the root holds defs


def test_two_tools_with_the_same_def_name_keep_their_own_defs() -> None:
    def tool(name: str, field: str) -> dict[str, Any]:
        return {"type": "function", "function": {"name": name, "parameters": {
            "type": "object", "properties": {"x": {"$ref": "#/$defs/Item"}},
            "$defs": {"Item": {"type": "object", "properties": {field: {"type": "string"}}}}}}}

    schema = reply_schema([tool("a", "alpha"), tool("b", "beta")])
    anyof = schema["properties"]["tool_calls"]["items"]["anyOf"]
    got = [_resolve(schema, t["properties"]["args"]["properties"]["x"]["$ref"]) for t in anyof]
    assert [list(g["properties"]) for g in got] == [["alpha"], ["beta"]]
