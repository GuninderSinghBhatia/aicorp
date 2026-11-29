"""Agent turns on the owner's ChatGPT plan (Responses API, store false, stream true), against
a fake streaming endpoint."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import openai
import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from aicorp.config import Settings
from aicorp.models.org import AgentSpec
from aicorp.runtime.chatgpt_llm import NAMESPACE, ChatGPTPlanLLM, ChatGPTUsageLimit
from aicorp.runtime.llm import make_llm

TOOL = {"type": "function", "function": {
    "name": "send_memo", "description": "send a memo",
    "parameters": {"type": "object", "properties": {"to": {"type": "string"}}, "required": ["to"]}}}


def _sse(*events: dict[str, Any]) -> bytes:
    out = []
    for i, e in enumerate(events):
        e = {"sequence_number": i, **e}
        out.append(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n")
    return "".join(out).encode()


def _response(output: list[dict[str, Any]], status: str = "completed", error: Any = None) -> dict[str, Any]:
    return {"id": "resp_1", "object": "response", "created_at": 1, "model": "gpt-6.1-sol",
            "status": status, "output": output, "error": error, "parallel_tool_calls": True,
            "tool_choice": "auto", "tools": [], "incomplete_details": None, "instructions": None,
            "metadata": None, "temperature": None, "top_p": None,
            "usage": {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150,
                      "input_tokens_details": {"cached_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 0}}}


class FakeAuth:
    def __init__(self) -> None:
        self.calls = 0

    def access_token(self) -> str:
        self.calls += 1
        return "plan-token"


class Wire:
    def __init__(self) -> None:
        self.requests: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.replies: list[bytes] = []

    def handler(self, req: httpx2.Request) -> httpx2.Response:
        self.requests.append((dict(req.headers), json.loads(req.content)))
        return httpx2.Response(200, content=self.replies.pop(0),
                               headers={"content-type": "text/event-stream"})

    def factory(self, token: str) -> openai.OpenAI:
        return openai.OpenAI(api_key=token, base_url="https://api.openai.com/v1", max_retries=0,
                             http_client=httpx2.Client(transport=httpx2.MockTransport(self.handler)))


def _agent() -> AgentSpec:
    return AgentSpec(run_id="r", name="builder", role="builder", team="eng", parent_id=None,
                     reports_to="owner", system_prompt="x", tools=[], model="chatgpt:gpt-6.1-sol",
                     budget_usd=1.0, depth=1)


@pytest.fixture
def wired(settings: Settings) -> tuple[ChatGPTPlanLLM, Wire]:
    wire = Wire()
    return ChatGPTPlanLLM(settings, auth=FakeAuth(), client_factory=wire.factory, sleep=lambda s: None), wire


def test_request_follows_the_plan_route_rules(wired: Any) -> None:
    llm, wire = wired
    wire.replies.append(_sse(
        {"type": "response.created", "response": _response([], status="in_progress")},
        {"type": "response.completed", "response": _response([
            {"type": "message", "id": "m1", "role": "assistant", "status": "completed",
             "content": [{"type": "output_text", "text": "On it.", "annotations": []}]},
            {"type": "function_call", "id": "fc1", "call_id": "call_1", "name": "send_memo",
             "arguments": "{\"to\": \"amy\"}", "namespace": NAMESPACE, "status": "completed"}])}))
    msgs = [SystemMessage("You are a builder."), SystemMessage("Be brief."), HumanMessage("Go.")]
    resp = llm.call(_agent(), msgs, [TOOL])
    headers, body = wire.requests[-1]
    assert headers["authorization"] == "Bearer plan-token"
    assert body["model"] == "gpt-6.1-sol"
    assert body["store"] is False and body["stream"] is True
    assert body["instructions"] == "You are a builder.\n\nBe brief."
    assert body["input"] == [{"role": "user", "content": "Go."}]
    for banned in ("temperature", "top_p", "max_output_tokens", "previous_response_id", "metadata", "user"):
        assert banned not in body
    assert body["tools"] == [{"type": "namespace", "name": NAMESPACE, "description": body["tools"][0]["description"],
                              "tools": [{"type": "function", "name": "send_memo", "description": "send a memo",
                                         "parameters": TOOL["function"]["parameters"]}]}]
    assert resp.model == "chatgpt:gpt-6.1-sol"
    assert resp.usage.tokens_in == 120 and resp.usage.tokens_out == 30
    assert resp.message.content == "On it."
    assert resp.message.tool_calls == [{"name": "send_memo", "args": {"to": "amy"}, "id": "call_1", "type": "tool_call"}]


def test_history_replays_calls_and_outputs(wired: Any) -> None:
    llm, wire = wired
    wire.replies.append(_sse({"type": "response.completed", "response": _response([
        {"type": "message", "id": "m2", "role": "assistant", "status": "completed",
         "content": [{"type": "output_text", "text": "Done.", "annotations": []}]}])}))
    history = [
        SystemMessage("sys"), HumanMessage("Go."),
        AIMessage(content="Sending.", tool_calls=[{"name": "send_memo", "args": {"to": "amy"}, "id": "call_1"}]),
        ToolMessage("sent", tool_call_id="call_1"),
    ]
    llm.call(_agent(), history, [TOOL])
    _, body = wire.requests[-1]
    assert body["input"] == [
        {"role": "user", "content": "Go."},
        {"role": "assistant", "content": "Sending."},
        {"type": "function_call", "call_id": "call_1", "name": "send_memo",
         "arguments": json.dumps({"to": "amy"}), "namespace": NAMESPACE},
        {"type": "function_call_output", "call_id": "call_1", "output": "sent"},
    ]


def test_usage_limit_is_a_clear_non_retried_error(wired: Any) -> None:
    llm, wire = wired
    wire.replies.append(_sse({"type": "response.failed", "response": _response(
        [], status="failed", error={"code": "subscription_sharing_usage_limit_exceeded", "message": "limit"})}))
    with pytest.raises(ChatGPTUsageLimit, match="limit"):
        llm.call(_agent(), [HumanMessage("Go.")], [])
    assert len(wire.requests) == 1


def test_a_stream_without_completion_is_an_error(wired: Any) -> None:
    llm, wire = wired
    for _ in range(3):
        wire.replies.append(_sse({"type": "response.created", "response": _response([], status="in_progress")}))
    with pytest.raises(Exception, match="completed"):
        llm.call(_agent(), [HumanMessage("Go.")], [])


def test_make_llm_routes_chatgpt_models(settings: Settings) -> None:
    client = make_llm(settings)
    assert client.route("chatgpt:gpt-6.1-sol").__class__.__name__ == "ChatGPTPlanLLM"
    assert client.route("anthropic:claude-haiku-5-5").__class__.__name__ == "LangChainLLM"


def test_chatgpt_models_have_a_modest_notional_price(settings: Settings) -> None:
    p = settings.price_for("chatgpt:gpt-6.1-sol")
    assert 0 < p.input_per_mtok <= 5 and 0 < p.output_per_mtok <= 20
