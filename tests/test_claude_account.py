"""Connect a Claude Console account (docs/claude-connect-plan.md, Path A).

No real API call is made: Claude requests go through a mock HTTP transport, the keyring is
the in-memory one from conftest, and `ant` profiles are switched off there."""

from __future__ import annotations

import json
import types
import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import anthropic
import httpx2
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from aicorp import account, credentials
from aicorp.api.app import create_app
from aicorp.config import Settings
from aicorp.models.org import AgentSpec
from aicorp.runtime.llm import (
    LangChainLLM,
    ModelRefused,
    anthropic_chat_model,
    content_text,
    server_fallback_models,
)

KEY = "sk-ant-api03-" + "A" * 80 + "wxyz"


# ---- credentials -------------------------------------------------------------------------


def test_not_connected_by_default(settings: Settings) -> None:
    st = credentials.status(settings.home)
    assert (st.connected, st.method, st.hint) == (False, "none", "")


def test_save_resolve_and_clear_via_keyring(settings: Settings, _isolated_claude_credentials: Any) -> None:
    assert credentials.save_key(settings.home, "  " + KEY + "\n") == "keyring"
    assert credentials.resolve_api_key(settings.home) == (KEY, "keyring")
    st = credentials.status(settings.home)
    assert st.connected and st.hint == "sk-ant-…wxyz" and KEY not in json.dumps(st.as_dict())
    assert not (settings.home / "secrets").exists()  # nothing on disk
    assert credentials.clear_key(settings.home)
    assert credentials.status(settings.home).method == "none"


def test_file_fallback_without_a_keyring(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "_keyring", lambda: None)
    assert credentials.save_key(settings.home, KEY) == "file"
    assert credentials.resolve_api_key(settings.home) == (KEY, "file")
    assert credentials.clear_key(settings.home)
    assert not (settings.home / "secrets" / "anthropic.key").exists()


def test_env_var_wins(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    credentials.save_key(settings.home, KEY)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-" + "E" * 40)
    assert credentials.resolve_api_key(settings.home)[1] == "env"


def test_profile_is_detected_not_read(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "has_cli_profile", lambda: True)
    assert credentials.resolve_api_key(settings.home) == (None, "profile")
    assert credentials.status(settings.home).connected


@pytest.mark.parametrize("bad", ["", "hello", "sk-ant-admin01-" + "a" * 40, "sk-proj-abc",
                                 "sk-ant-api03-short"])
def test_bad_keys_are_refused(settings: Settings, bad: str) -> None:
    with pytest.raises(credentials.CredentialError):
        credentials.save_key(settings.home, bad)
    assert credentials.status(settings.home).method == "none"


# ---- Claude requests through a mock transport -------------------------------------------


class Wire:
    """A mock Anthropic API: records each request, answers from a queue."""

    def __init__(self) -> None:
        self.requests: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.replies: list[dict[str, Any]] = []

    def handler(self, req: httpx2.Request) -> httpx2.Response:
        self.requests.append((dict(req.headers), json.loads(req.content)))
        return httpx2.Response(200, json=self.replies.pop(0))

    def client(self) -> anthropic.Anthropic:
        return anthropic.Anthropic(api_key=KEY, max_retries=0,
                                   http_client=httpx2.Client(transport=httpx2.MockTransport(self.handler)))

    @staticmethod
    def message(content: list[dict[str, Any]], *, model: str = "claude-opus-5-5",
                stop: str = "end_turn", **extra: Any) -> dict[str, Any]:
        return {"id": "msg_1", "type": "message", "role": "assistant", "model": model,
                "content": content, "stop_reason": stop, "stop_sequence": None,
                "usage": {"input_tokens": 1200, "output_tokens": 300}, **extra}


def _agent(role: str, model: str) -> AgentSpec:
    return AgentSpec(run_id="r1", name=role, role=role, team="t", parent_id=None,
                     reports_to="owner", system_prompt="x", tools=[], model=model,
                     budget_usd=1.0, depth=0)


TOOL = {"type": "function", "function": {
    "name": "send_memo", "description": "send a memo",
    "parameters": {"type": "object", "properties": {"to": {"type": "string"}},
                   "required": ["to"]}}}


@pytest.fixture
def wired(settings: Settings) -> Iterator[Callable[[str, str], tuple[LangChainLLM, Wire, AgentSpec]]]:
    def make(role: str, model_id: str) -> tuple[LangChainLLM, Wire, AgentSpec]:
        wire = Wire()
        llm = LangChainLLM(settings=settings, max_tokens=settings.max_tokens_per_call)
        effort = llm._effort(role)
        llm._models[f"anthropic:{model_id}|{effort or ''}"] = anthropic_chat_model(
            model_id, settings=settings, max_tokens=settings.max_tokens_per_call,
            effort=effort, client=wire.client())
        return llm, wire, _agent(role, f"anthropic:{model_id}")
    yield make


def test_opus_request_shape(wired: Any) -> None:
    llm, wire, ceo = wired("ceo", "claude-opus-5-5")
    wire.replies.append(Wire.message([
        {"type": "thinking", "thinking": "", "signature": "sig"},
        {"type": "text", "text": "Sending."},
        {"type": "tool_use", "id": "tu1", "name": "send_memo", "input": {"to": "builder"}}],
        stop="tool_use"))
    resp = llm.call(ceo, [SystemMessage("You are the CEO."), HumanMessage("Plan.")], [TOOL])
    headers, body = wire.requests[-1]
    assert body["model"] == "claude-opus-5-5"
    assert body["thinking"] == {"type": "adaptive"}
    assert body["output_config"] == {"effort": "medium"}
    assert body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in headers.get("anthropic-beta", "")
    assert body["max_tokens"] == 4096
    for sampling in ("temperature", "top_p", "top_k"):
        assert sampling not in body  # rejected by current models
    assert body["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert headers["authorization"] == f"Bearer {KEY}"
    assert resp.model == "anthropic:claude-opus-5-5" and resp.fallback_from is None
    assert resp.message.tool_calls[0]["name"] == "send_memo"
    assert content_text(resp.message.content) == "Sending."


def test_haiku_gets_low_effort_and_no_server_fallback(wired: Any) -> None:
    llm, wire, builder = wired("builder", "claude-haiku-5-5")
    wire.replies.append(Wire.message([{"type": "text", "text": "ok"}], model="claude-haiku-5-5"))
    llm.call(builder, [HumanMessage("hi")], [])
    headers, body = wire.requests[-1]
    assert body["output_config"] == {"effort": "low"}
    assert "fallbacks" not in body and "server-side-fallback" not in headers.get("anthropic-beta", "")


def test_thinking_blocks_replay_unchanged_and_fallback_block_is_wire_shaped(wired: Any) -> None:
    llm, wire, ceo = wired("ceo", "claude-opus-5-5")
    wire.replies.append(Wire.message([
        {"type": "thinking", "thinking": "", "signature": "sig1"},
        {"type": "tool_use", "id": "tu1", "name": "send_memo", "input": {"to": "b"}}],
        stop="tool_use"))
    msgs: list[Any] = [SystemMessage("s"), HumanMessage("go")]
    first = llm.call(ceo, msgs, [TOOL])
    msgs += [first.message, ToolMessage("sent", tool_call_id="tu1")]
    wire.replies.append(Wire.message([
        {"type": "fallback", "from": {"model": "claude-opus-5-5"},
         "to": {"model": "claude-opus-4-8"}},
        {"type": "text", "text": "Done."}], model="claude-opus-4-8"))
    second = llm.call(ceo, msgs, [TOOL])
    assert wire.requests[-1][1]["messages"][1]["content"][0] == {
        "type": "thinking", "thinking": "", "signature": "sig1"}
    # served by the fallback: billed at its price, and llm.fallback is emitted upstream
    assert second.model == "anthropic:claude-opus-4-8"
    assert second.fallback_from == "anthropic:claude-opus-5-5"
    msgs += [second.message, HumanMessage("next")]
    wire.replies.append(Wire.message([{"type": "text", "text": "ok"}]))
    llm.call(ceo, msgs, [TOOL])
    echoed = wire.requests[-1][1]["messages"][3]["content"][0]
    assert echoed == {"type": "fallback", "from": {"model": "claude-opus-5-5"},
                      "to": {"model": "claude-opus-4-8"}}


def test_refusal_raises_model_refused_without_the_explanation(wired: Any) -> None:
    llm, wire, builder = wired("builder", "claude-haiku-5-5")
    wire.replies.append(Wire.message([], model="claude-haiku-5-5", stop="refusal",
                                     stop_details={"type": "refusal", "category": "cyber",
                                                   "explanation": "SECRET-ECHO"}))
    with pytest.raises(ModelRefused) as info:
        llm.call(builder, [HumanMessage("x")], [])
    assert info.value.category == "cyber" and "SECRET-ECHO" not in str(info.value)


def test_server_fallback_targets_are_priced_into_the_reservation(settings: Settings) -> None:
    assert server_fallback_models(settings, "anthropic:claude-opus-5-5") == [
        "anthropic:claude-opus-5", "anthropic:claude-opus-4-8"]
    assert server_fallback_models(settings, "anthropic:claude-haiku-5-5") == []
    settings.anthropic_server_fallback = False
    assert server_fallback_models(settings, "anthropic:claude-opus-5-5") == []
    for model in ("anthropic:claude-opus-5", "anthropic:claude-opus-4-8"):
        assert model in settings.prices  # never the expensive unknown-model default


def test_every_default_role_model_has_a_price(settings: Settings) -> None:
    for model in settings.role_models.values():
        assert model in settings.prices, model


def test_no_credential_is_a_clear_error(settings: Settings) -> None:
    with pytest.raises(credentials.CredentialError, match="connect your Claude account"):
        anthropic_chat_model("claude-haiku-5-5", settings=settings, max_tokens=100, effort="low")


def test_content_text_reads_only_text_blocks() -> None:
    assert content_text("plain") == "plain"
    assert content_text([{"type": "thinking", "thinking": "hidden", "signature": "s"},
                         {"type": "text", "text": "a"}, {"type": "tool_use", "id": "x"},
                         {"type": "text", "text": "b"}]) == "ab"
    assert content_text(None) == ""


# ---- test call ---------------------------------------------------------------------------


def test_test_connection_reports_cost(settings: Settings) -> None:
    wire = Wire()
    wire.replies.append(Wire.message([{"type": "thinking", "thinking": "", "signature": "s"},
                                      {"type": "text", "text": "ready"}],
                                     model="claude-haiku-5-5"))
    res = account.test_connection(settings, client=wire.client())
    assert res["ok"] and res["model"] == "claude-haiku-5-5" and res["reply"] == "ready"
    assert res["cost_usd"] == pytest.approx((1200 * 0.10 + 300 * 0.50) / 1e6)
    assert wire.requests[-1][1]["output_config"] == {"effort": "low"}


def test_test_connection_maps_a_rejected_key(settings: Settings) -> None:
    def deny(req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"type": "error", "error": {
            "type": "authentication_error", "message": "invalid x-api-key " + KEY}})

    client = anthropic.Anthropic(api_key=KEY, max_retries=0,
                                 http_client=httpx2.Client(transport=httpx2.MockTransport(deny)))
    res = account.test_connection(settings, client=client)
    assert not res["ok"] and "rejected" in res["reason"] and KEY not in json.dumps(res)


def test_test_connection_without_credential(settings: Settings) -> None:
    res = account.test_connection(settings)
    assert not res["ok"] and "connect" in res["reason"]


# ---- models per role ---------------------------------------------------------------------


def test_set_models_persists_and_from_env_reads_it(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    account.set_models(settings, {"default": "anthropic:claude-sonnet-5-5"}, {"ceo": "high"})
    assert settings.role_models["default"] == "anthropic:claude-sonnet-5-5"
    assert settings.role_effort["ceo"] == "high"
    monkeypatch.setenv("AICORP_HOME", str(settings.home))
    monkeypatch.delenv("AICORP_MODEL_CHEAP", raising=False)
    fresh = Settings.from_env()
    assert fresh.role_models["default"] == "anthropic:claude-sonnet-5-5"
    assert fresh.role_effort["ceo"] == "high"
    monkeypatch.setenv("AICORP_MODEL_CHEAP", "anthropic:claude-haiku-5-5")
    assert Settings.from_env().role_models["default"] == "anthropic:claude-haiku-5-5"  # env wins


@pytest.mark.parametrize("models,effort", [({"ceo": "mystery:gpt"}, None),
                                           ({"janitor": "anthropic:claude-haiku-5-5"}, None),
                                           (None, {"ceo": "extreme"})])
def test_set_models_rejects_unknown_values(settings: Settings, models: Any, effort: Any) -> None:
    with pytest.raises(ValueError):
        account.set_models(settings, models, effort)


# ---- API ---------------------------------------------------------------------------------


@pytest.fixture
def real_api(settings: Settings) -> Iterator[TestClient]:
    """A server WITHOUT --fake (no run is started against a real provider here), with the
    real role defaults (the shared fixture puts every role on the fake model)."""
    settings.role_models = Settings(home=settings.home).role_models
    app = create_app(settings, fake=False, poll_interval_s=0.02)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client


def test_api_connect_flow_never_echoes_the_key(real_api: TestClient, settings: Settings,
                                               caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    a = real_api.get("/api/account").json()
    assert a["connected"] is False and a["needs_connection"] is True
    assert a["role_models"]["ceo"] == "anthropic:claude-opus-5-5"
    # starting a real run without a credential is refused up front
    r = real_api.post("/api/runs", json={"goal": "build x"})
    assert r.status_code == 409 and "connect your Claude account" in r.json()["detail"]

    bad = real_api.post("/api/account/key", json={"key": "nope"})
    assert bad.status_code == 422
    ok = real_api.post("/api/account/key", json={"key": KEY})
    assert ok.status_code == 200
    body = ok.json()
    assert body["connected"] and body["hint"] == "sk-ant-…wxyz" and body["saved_to"] == "keyring"
    assert KEY not in ok.text and KEY not in real_api.get("/api/account").text
    assert real_api.get("/api/account").json()["needs_connection"] is False

    gone = real_api.request("DELETE", "/api/account/key", json={})
    assert gone.status_code == 200 and gone.json()["removed"] is True
    assert real_api.get("/api/account").json()["connected"] is False
    assert KEY not in caplog.text
    # nothing under the data dir holds the key
    for path in Path(settings.home).rglob("*"):
        if path.is_file():
            assert KEY.encode() not in path.read_bytes(), path


def test_api_models_roundtrip(real_api: TestClient, settings: Settings) -> None:
    r = real_api.put("/api/account/models", json={
        "role_models": {"default": "anthropic:claude-sonnet-5-5"},
        "role_effort": {"tester": "high"}})
    assert r.status_code == 200
    assert r.json()["role_models"]["default"] == "anthropic:claude-sonnet-5-5"
    assert settings.role_models["default"] == "anthropic:claude-sonnet-5-5"  # live
    assert json.loads((settings.home / "models.json").read_text())["role_effort"] == {"tester": "high"}
    assert real_api.put("/api/account/models",
                        json={"role_models": {"ceo": "x:y"}}).status_code == 422


def test_fake_server_never_needs_a_connection(settings: Settings) -> None:
    app = create_app(settings, fake=True, demo="todo", poll_interval_s=0.02)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        a = client.get("/api/account").json()
        assert a["fake"] is True and a["needs_connection"] is False


def test_cli_run_without_credential_explains(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    from aicorp.cli import EXIT_USAGE, main

    monkeypatch.setenv("AICORP_HOME", str(settings.home))
    monkeypatch.delenv("AICORP_MODEL_STRONG", raising=False)
    monkeypatch.delenv("AICORP_MODEL_CHEAP", raising=False)
    assert main(["run", "build x", "--yes"]) == EXIT_USAGE
    assert "connect your Claude account" in capsys.readouterr().err
    assert main(["account"]) == 0
    assert "not connected" in capsys.readouterr().out


# ---- "Sign in with Claude" button (Anthropic's own CLI login: `ant auth login`) --------


class FakeProc:
    def __init__(self) -> None:
        self.done = False

    def poll(self) -> int | None:
        return 0 if self.done else None


@pytest.fixture
def ant(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"popen": [], "run": []}

    def fake_popen(argv: list[str], **kw: Any) -> FakeProc:
        seen["popen"].append((argv, kw))
        seen["proc"] = FakeProc()
        return seen["proc"]

    def fake_run(argv: list[str], **kw: Any) -> Any:
        seen["run"].append((argv, kw))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(account.shutil, "which", lambda name: "C:/tools/ant.exe" if name == "ant" else None)
    monkeypatch.setattr(account.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(account.subprocess, "run", fake_run)
    monkeypatch.setattr(account, "_login_proc", None)
    return seen


def test_claude_sign_in_runs_anthropics_own_login(real_api: TestClient, ant: dict[str, Any],
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-" + "s" * 40)
    a = real_api.get("/api/account").json()
    assert a["claude_cli"] is True
    r = real_api.post("/api/account/claude/sign-in", json={})
    assert r.status_code == 202 and r.json()["started"] is True
    argv, kw = ant["popen"][0]
    assert argv == ["C:/tools/ant.exe", "auth", "login"]
    # a stale key in the environment would shadow the new login: never pass it on
    assert "ANTHROPIC_API_KEY" not in kw["env"] and "ANTHROPIC_AUTH_TOKEN" not in kw["env"]
    # a second click while the browser is still open does not start another login
    again = real_api.post("/api/account/claude/sign-in", json={})
    assert again.status_code == 202 and again.json()["started"] is False
    assert len(ant["popen"]) == 1


def test_claude_sign_in_without_the_cli_explains_how_to_get_it(real_api: TestClient,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(account.shutil, "which", lambda name: None)
    assert real_api.get("/api/account").json()["claude_cli"] is False
    r = real_api.post("/api/account/claude/sign-in", json={})
    assert r.status_code == 409
    assert "github.com/anthropics/anthropic-cli" in r.json()["detail"]


def test_claude_sign_in_only_on_this_computer(settings: Settings, ant: dict[str, Any]) -> None:
    app = create_app(settings, fake=False, poll_interval_s=0.02)
    with TestClient(app, base_url="http://office.example:8765") as c:
        r = c.post("/api/account/claude/sign-in", json={}, headers={"host": "127.0.0.1:8765"})
    assert r.status_code in (202, 409)  # the Host check decides; never from another machine
    app2 = create_app(settings, fake=False, poll_interval_s=0.02, allowed_hosts=["office.example"],
                      bind_host="127.0.0.1")
    with TestClient(app2, base_url="http://office.example:8765") as c:
        r = c.post("/api/account/claude/sign-in", json={})
    assert r.status_code == 409 and "this computer" in r.json()["detail"]


def test_claude_sign_out_runs_ant_logout(real_api: TestClient, ant: dict[str, Any]) -> None:
    r = real_api.post("/api/account/claude/sign-out", json={})
    assert r.status_code == 200
    assert ant["run"][0][0] == ["C:/tools/ant.exe", "auth", "logout"]
