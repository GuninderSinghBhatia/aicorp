"""LLM layer. Part C 2.12.

FROZEN CONTRACT (Phase 0): LLMResponse, LLMClient, governed_call.
S3 Runtime implements: LangChainLLM (below the marker).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Protocol

from langchain_core.messages import AIMessage, BaseMessage
from pydantic import BaseModel, ConfigDict

from aicorp.models.budget import Usage
from aicorp.models.events import EventType
from aicorp.models.org import AgentSpec

if TYPE_CHECKING:
    from aicorp.services import Services


class LLMResponse(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    message: AIMessage  # may carry .tool_calls: [{"name", "args", "id"}]
    usage: Usage
    model: str


class LLMClient(Protocol):
    def call(
        self,
        agent: AgentSpec,
        messages: Sequence[BaseMessage],
        tools: Sequence[dict[str, Any]],
    ) -> LLMResponse:
        """Call agent.model with messages and OpenAI-format tool schemas
        ({"type": "function", "function": {"name", "description", "parameters"}}).
        Must extract token usage. Must not log or return secrets."""
        ...


def governed_call(
    services: "Services",
    agent: AgentSpec,
    messages: Sequence[BaseMessage],
    tools: Sequence[dict[str, Any]],
) -> LLMResponse:
    """The ONLY way runtime and roles code may call an LLM.

    gate.check -> llm.call -> emit llm.call event -> ledger.charge (emits budget.charged).
    Raises Halted / TurnAborted from the gate.
    """
    services.gate.check(agent)
    resp = services.llm.call(agent, messages, tools)
    cost = services.ledger.cost_of(resp.model, resp.usage)
    services.store.events.emit(
        agent.run_id,
        EventType.LLM_CALL,
        agent.id,
        payload={
            "model": resp.model,
            "agent_name": agent.name,
            "tool_calls": [tc["name"] for tc in resp.message.tool_calls],
            "text": _preview(resp.message.content),
        },
        tokens_in=resp.usage.tokens_in,
        tokens_out=resp.usage.tokens_out,
        cost_usd=cost,
    )
    services.ledger.charge(agent.run_id, agent.id, resp.model, resp.usage)
    return resp


def _preview(content: Any, limit: int = 500) -> str:
    text = content if isinstance(content, str) else str(content)
    return text if len(text) <= limit else text[:limit] + "..."


# ============================================================================
# S3 Runtime implements below this line.
# ============================================================================


class LangChainLLM:
    """Real provider-agnostic client via langchain `init_chat_model`.

    - model strings are "provider:model" (e.g. "anthropic:claude-haiku-5-5").
    - cache one chat model per model string; bind_tools(tools) when tools is non-empty.
    - usage from AIMessage.usage_metadata (input_tokens / output_tokens), 0 if missing.
    - retry transient errors with exponential backoff (max 3 attempts).
    """

    def call(
        self,
        agent: AgentSpec,
        messages: Sequence[BaseMessage],
        tools: Sequence[dict[str, Any]],
    ) -> LLMResponse:
        raise NotImplementedError("S3 Runtime")
