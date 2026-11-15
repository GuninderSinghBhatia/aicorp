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
    """Truncated, redacted text for the llm.call event (secrets never reach the log)."""
    from aicorp.redact import redact  # local import: leaves the frozen import block as-is

    text = redact(content if isinstance(content, str) else str(content))
    return text if len(text) <= limit else text[:limit] + "..."


# ============================================================================
# S3 Runtime implements below this line.
# ============================================================================

import logging  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from collections.abc import Callable  # noqa: E402

_log = logging.getLogger(__name__)

# HTTP status codes worth retrying: timeouts, conflicts, rate limits, server errors and
# Anthropic's "overloaded" (529).
_TRANSIENT_STATUS = frozenset({408, 409, 429, 500, 502, 503, 504, 529})
# Provider SDK exception class names that mean "try again" (checked by name so this module
# imports no provider SDK).
_TRANSIENT_NAMES = (
    "RateLimit",
    "Timeout",
    "APIConnection",
    "ConnectionError",
    "InternalServer",
    "ServiceUnavailable",
    "Overloaded",
)


def is_transient(exc: BaseException) -> bool:
    """True for errors a retry can fix (rate limit, timeout, connection, 5xx)."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int) and status in _TRANSIENT_STATUS:
        return True
    names = [cls.__name__ for cls in type(exc).__mro__]
    return any(marker in name for name in names for marker in _TRANSIENT_NAMES)


class LangChainLLM:
    """Real provider-agnostic client via langchain `init_chat_model`.

    - model strings are "provider:model" (e.g. "anthropic:claude-haiku-5-5").
    - cache one chat model per model string; bind_tools(tools) when tools is non-empty.
    - usage from AIMessage.usage_metadata (input_tokens / output_tokens), 0 if missing.
    - retry transient errors with exponential backoff (max 3 attempts).
    """

    def __init__(
        self,
        *,
        max_attempts: int = 3,
        base_delay_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.max_attempts = max_attempts
        self.base_delay_s = base_delay_s
        self._sleep = sleep
        self._models: dict[str, Any] = {}
        self._lock = threading.Lock()

    def _chat_model(self, model: str) -> Any:
        with self._lock:
            if model not in self._models:
                from langchain.chat_models import init_chat_model

                # Provider packages read their own API keys from the environment.
                self._models[model] = init_chat_model(model)
            return self._models[model]

    def call(
        self,
        agent: AgentSpec,
        messages: Sequence[BaseMessage],
        tools: Sequence[dict[str, Any]],
    ) -> LLMResponse:
        chat = self._chat_model(agent.model)
        runnable = chat.bind_tools(list(tools)) if tools else chat
        msg: Any = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                msg = runnable.invoke(list(messages))
                break
            except Exception as exc:
                if attempt >= self.max_attempts or not is_transient(exc):
                    raise
                delay = self.base_delay_s * (2 ** (attempt - 1))
                # Log the error type only: provider messages can echo request details.
                _log.warning(
                    "transient LLM error (%s) for model %s, attempt %d/%d, retrying in %.1fs",
                    type(exc).__name__, agent.model, attempt, self.max_attempts, delay,
                )
                self._sleep(delay)
        if not isinstance(msg, AIMessage):
            msg = AIMessage(content=getattr(msg, "content", str(msg)))
        meta = msg.usage_metadata or {}
        usage = Usage(
            tokens_in=int(meta.get("input_tokens", 0) or 0),
            tokens_out=int(meta.get("output_tokens", 0) or 0),
        )
        return LLMResponse(message=msg, usage=usage, model=agent.model)
