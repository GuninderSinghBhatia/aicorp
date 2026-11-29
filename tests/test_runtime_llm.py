"""LangChainLLM tests with a fake chat model (no network, no API keys)."""

from __future__ import annotations

from typing import Any

import langchain.chat_models
import pytest
from langchain_core.messages import AIMessage, HumanMessage

from aicorp.models.org import AgentSpec
from aicorp.runtime.llm import LangChainLLM, is_transient


class RateLimitError(Exception):
    """Named like provider SDK rate-limit errors."""


class AuthenticationError(Exception):
    status_code = 401


class StatusError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"status {status_code}")
        self.status_code = status_code


class FakeChat:
    def __init__(self, model: str, outcomes: list[Any]) -> None:
        self.model = model
        self.outcomes = outcomes
        self.bound_tools: list[Any] | None = None
        self.invocations = 0

    def bind_tools(self, tools: list[Any]) -> "FakeChat":
        self.bound_tools = tools
        return self

    def invoke(self, messages: list[Any]) -> Any:
        self.invocations += 1
        item = self.outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _agent(model: str = "anthropic:claude-haiku-5-5") -> AgentSpec:
    return AgentSpec(run_id="r", name="builder", role="builder", team="eng", parent_id=None,
                     reports_to="owner", system_prompt="x", tools=[], model=model,
                     budget_usd=1.0, depth=1)


@pytest.fixture
def chats(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    created: dict[str, Any] = {"outcomes": [], "made": []}

    def fake_init(model: str, **kwargs: Any) -> FakeChat:
        chat = FakeChat(model, created["outcomes"])
        created["made"].append(chat)
        return chat

    monkeypatch.setattr(langchain.chat_models, "init_chat_model", fake_init)
    return created


def _reply(content: str = "hi", usage: dict[str, int] | None = None) -> AIMessage:
    msg = AIMessage(content=content)
    if usage is not None:
        msg.usage_metadata = {"input_tokens": usage["in"], "output_tokens": usage["out"],
                              "total_tokens": usage["in"] + usage["out"]}
    return msg


def test_usage_extracted_and_model_cached(chats: dict[str, Any]) -> None:
    chats["outcomes"].extend([_reply(usage={"in": 12, "out": 7}), _reply()])
    llm = LangChainLLM(sleep=lambda s: None)
    r1 = llm.call(_agent(), [HumanMessage(content="x")], [])
    assert (r1.usage.tokens_in, r1.usage.tokens_out) == (12, 7)
    assert r1.model == "anthropic:claude-haiku-5-5"
    r2 = llm.call(_agent(), [HumanMessage(content="x")], [])
    assert (r2.usage.tokens_in, r2.usage.tokens_out) == (0, 0)  # missing usage -> 0
    assert len(chats["made"]) == 1  # one chat model per model string
    assert chats["made"][0].model == "anthropic:claude-haiku-5-5"


def test_bind_tools_only_when_tools_given(chats: dict[str, Any]) -> None:
    chats["outcomes"].extend([_reply(), _reply()])
    llm = LangChainLLM(sleep=lambda s: None)
    llm.call(_agent(), [], [])
    assert chats["made"][0].bound_tools is None
    schema = {"type": "function", "function": {"name": "t", "description": "d", "parameters": {}}}
    llm.call(_agent(), [], [schema])
    assert chats["made"][0].bound_tools == [schema]


def test_transient_errors_retried_with_backoff(chats: dict[str, Any]) -> None:
    chats["outcomes"].extend([RateLimitError("slow down"), StatusError(503), _reply("ok")])
    delays: list[float] = []
    llm = LangChainLLM(sleep=delays.append, base_delay_s=0.5)
    resp = llm.call(_agent(), [], [])
    assert resp.message.content == "ok"
    assert delays == [0.5, 1.0]


def test_gives_up_after_three_attempts(chats: dict[str, Any]) -> None:
    chats["outcomes"].extend([TimeoutError(), TimeoutError(), TimeoutError(), _reply()])
    llm = LangChainLLM(sleep=lambda s: None)
    with pytest.raises(TimeoutError):
        llm.call(_agent(), [], [])
    assert chats["made"][0].invocations == 3


def test_non_transient_error_not_retried(chats: dict[str, Any]) -> None:
    chats["outcomes"].extend([AuthenticationError("bad key"), _reply()])
    llm = LangChainLLM(sleep=lambda s: None)
    with pytest.raises(AuthenticationError):
        llm.call(_agent(), [], [])
    assert chats["made"][0].invocations == 1


def test_is_transient_classification() -> None:
    assert is_transient(RateLimitError())
    assert is_transient(StatusError(429)) and is_transient(StatusError(529))
    assert is_transient(ConnectionError())
    assert not is_transient(StatusError(400))
    assert not is_transient(AuthenticationError())
    assert not is_transient(ValueError("bad"))


def test_max_tokens_passed_to_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []

    def fake_init(model: str, **kwargs: Any) -> FakeChat:
        seen.append(kwargs)
        return FakeChat(model, [_reply(usage={"in": 1, "out": 1})])

    monkeypatch.setattr(langchain.chat_models, "init_chat_model", fake_init)
    LangChainLLM(max_tokens=123, sleep=lambda s: None).call(_agent(), [], [])
    assert seen == [{"max_tokens": 123}]


def test_build_services_caps_output_tokens(settings: Any) -> None:
    from aicorp.services import build_services

    settings.max_tokens_per_call = 777
    # the client routes by provider; every non-ChatGPT model goes through LangChainLLM
    llm = build_services(settings).llm.route("anthropic:claude-haiku-5-5")
    assert isinstance(llm, LangChainLLM) and llm.max_tokens == 777
