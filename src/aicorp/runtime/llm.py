"""LLM layer. Part C 2.12.

FROZEN CONTRACT (Phase 0): LLMResponse, LLMClient, governed_call.
V1 fix F1: governed_call reserves the worst-case cost before each call (hard budget cap).
S3 Runtime implements: LangChainLLM (below the marker).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Protocol

from langchain_core.messages import AIMessage, BaseMessage
from pydantic import BaseModel, ConfigDict

from aicorp.errors import TurnAborted
from aicorp.governance.contracts import Reservation
from aicorp.models.budget import Usage
from aicorp.models.events import EventType
from aicorp.models.org import AgentSpec

if TYPE_CHECKING:
    from aicorp.services import Services


class LLMResponse(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    message: AIMessage  # may carry .tool_calls: [{"name", "args", "id"}]
    usage: Usage
    model: str  # the model that actually answered (the fallback model after a fallback)
    # V5 (S4): True when served from the response cache (usage = the original call's usage).
    cached: bool = False
    # V5 (S4): the primary model that failed when the fallback answered; governed_call
    # then emits llm.fallback.
    fallback_from: str | None = None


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
    *,
    kind: str = "agent_turn",
    decision: Any = None,
) -> LLMResponse:
    """The ONLY way runtime and roles code may call an LLM. The budget is a hard cap:

    route (runtime/router.py: the model for this call, at most one rung from agent.model)
    -> gate.check -> reserve the worst case at the routed model (estimated input tokens +
    settings.max_tokens_per_call output tokens) -> llm.call -> emit llm.call event ->
    ledger.settle (charges the actual usage, or the reserved worst case when the provider
    reported none; emits budget.charged) and releases the reservation. A failed call
    releases the reservation, charges nothing and emits an llm.call event with payload
    error=<exception type name>. Raises Halted / TurnAborted from the gate or the reservation.

    `kind` names the call site for the router ("ceo_plan", "tester_review", ...). An agent
    turn passes the `decision` it made once for the whole turn instead.
    """
    from aicorp.observability import tracing
    from aicorp.runtime import router

    if decision is None:
        decision = router.route_call(services, agent, messages, tools, kind=kind)
    with tracing.span("llm.call", run_id=agent.run_id, agent_id=agent.id, model=agent.model):
        return _governed_call(services, agent, messages, tools, tracing, decision)


def _governed_call(
    services: "Services",
    agent: AgentSpec,
    messages: Sequence[BaseMessage],
    tools: Sequence[dict[str, Any]],
    tracing: Any,
    decision: Any = None,
) -> LLMResponse:
    services.gate.check(agent)
    estimate = estimate_usage(messages, tools, services.settings.max_tokens_per_call)
    route_fields: dict[str, Any] = {}
    if decision is not None and decision.routed:
        target, reason = decision.model, decision.reason
        if target != agent.model:
            routed = agent.model_copy(update={"model": target})
            # A step up must fit: if the routed model's worst case cannot be reserved,
            # stay on the agent's own model rather than abort the turn.
            if (services.ledger.cost_of(target, estimate)
                    > services.ledger.cost_of(agent.model, estimate)
                    and not _routable(services, routed, estimate)):
                reason += "; step up does not fit the budget"
            else:
                route_fields["routed_from"] = agent.model
                agent = routed
        route_fields["difficulty"] = decision.difficulty
        route_fields["route_reason"] = reason
        if decision.learned_score is not None:
            route_fields["learned_score"] = round(decision.learned_score, 2)
    # Reserve for the dearest model this call may be answered by: a fallback model
    # (settings.fallback_model) is priced in too, so a pricier fallback cannot overshoot
    # the agent budget or the company cap.
    models = _answering_models(services, agent)
    worst = max(services.ledger.cost_of(m, estimate) for m in models)
    reservation = _reserve(services, agent, worst)
    try:
        try:
            resp = services.llm.call(agent, messages, tools)
        except Exception as exc:
            services.store.events.emit(
                agent.run_id,
                EventType.LLM_CALL,
                agent.id,
                payload={
                    "model": agent.model,
                    "agent_name": agent.name,
                    "error": type(exc).__name__,  # never the message: it can echo the request
                    "reserved_usd": reservation.usd,
                    **route_fields,
                },
            )
            tracing.after_llm_call(services, agent, model=agent.model, tokens_in=0,
                                   tokens_out=0, cost_usd=0.0, error=type(exc).__name__)
            raise
        estimated = resp.usage.tokens_in == 0 and resp.usage.tokens_out == 0
        cost = reservation.usd if estimated else services.ledger.cost_of(resp.model, resp.usage)
        payload: dict[str, Any] = {
            "model": resp.model,
            "agent_name": agent.name,
            "tool_calls": [tc["name"] for tc in resp.message.tool_calls],
            "text": _preview(resp.message.content),
            "reserved_usd": reservation.usd,
            **route_fields,
        }
        if estimated:
            payload["estimated"] = True
        if resp.cached:
            payload["cached"] = True
        if resp.fallback_from:
            payload["fallback_from"] = resp.fallback_from
            services.store.events.emit(
                agent.run_id, EventType.LLM_FALLBACK, agent.id,
                payload={"agent_name": agent.name, "from_model": resp.fallback_from,
                         "to_model": resp.model},
            )
        try:
            services.store.events.emit(
                agent.run_id,
                EventType.LLM_CALL,
                agent.id,
                payload=payload,
                tokens_in=resp.usage.tokens_in,
                tokens_out=resp.usage.tokens_out,
                cost_usd=cost,
            )
        finally:
            # The call happened: charge it even if the event could not be written.
            services.ledger.settle(reservation, resp.model, resp.usage)
        tracing.after_llm_call(services, agent, model=resp.model, tokens_in=resp.usage.tokens_in,
                               tokens_out=resp.usage.tokens_out, cost_usd=cost)
        return resp
    finally:
        services.ledger.release(reservation)  # no-op once settled


def _answering_models(services: "Services", agent: AgentSpec) -> list[str]:
    models = [agent.model]
    fallback = getattr(services.settings, "fallback_model", None)
    if fallback and fallback != agent.model:
        models.append(fallback)
    # Anthropic's server-side fallback may answer with another model (billed at its rate).
    models += server_fallback_models(services.settings, agent.model)
    return models


def _routable(services: "Services", agent: AgentSpec, estimate: Usage) -> bool:
    from aicorp.runtime.router import affordable

    worst = max(services.ledger.cost_of(m, estimate) for m in _answering_models(services, agent))
    return affordable(services, agent, worst)


def _reserve(services: "Services", agent: AgentSpec, usd: float) -> Reservation:
    try:
        return services.ledger.reserve(agent.run_id, agent.id, usd)
    except TurnAborted as exc:
        if exc.reason == "agent_budget_exceeded":
            # The ledger now reads this agent as exhausted, so the gate's agent-budget
            # check emits budget.exceeded once, escalates to the manager and raises.
            services.gate.check(agent)
        raise


def estimate_usage(
    messages: Sequence[BaseMessage], tools: Sequence[dict[str, Any]], max_tokens: int
) -> Usage:
    """Worst case for one call: input ~ ceil(chars / 3) of messages + tool schemas
    (conservative: English runs about 4 chars per token), output = max_tokens."""
    chars = sum(len(_message_text(m)) for m in messages)
    if tools:
        chars += len(json.dumps(list(tools), default=str))
    return Usage(tokens_in=-(-chars // 3), tokens_out=max_tokens)


def _message_text(m: BaseMessage) -> str:
    text = m.content if isinstance(m.content, str) else json.dumps(m.content, default=str)
    calls = getattr(m, "tool_calls", None)
    if calls:
        text += json.dumps(calls, default=str)
    return text


def _preview(content: Any, limit: int = 500) -> str:
    """Truncated, redacted text for the llm.call event (secrets never reach the log)."""
    from aicorp.redact import redact  # local import: leaves the frozen import block as-is

    text = redact(content_text(content))
    return text if len(text) <= limit else text[:limit] + "..."


def content_text(content: Any) -> str:
    """The plain text of a message's content. Claude models with thinking on reply with a
    list of blocks (thinking, text, tool_use, fallback): only the text blocks are words
    meant for a reader; thinking blocks are kept in the message (it is replayed unchanged)
    but never shown or parsed."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return "" if content is None else str(content)
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "".join(parts)


# Claude models that accept Anthropic's server-side `fallbacks: "default"` (a refused
# request is retried on another model in the same round trip). Haiku 5.5 has none.
SERVER_FALLBACK_MODELS = frozenset({
    "claude-opus-5-5", "claude-opus-5", "claude-fable-5-2", "claude-fable-5-1",
    "claude-sonnet-5-5",
})
# Models the server may answer with after a decline: priced into the reservation.
SERVER_FALLBACK_TARGETS = ("anthropic:claude-opus-5", "anthropic:claude-opus-4-8")


def _anthropic_id(model: str) -> str | None:
    provider, _, name = model.partition(":")
    return name.strip() if provider.strip().lower() == "anthropic" and name else None


def server_fallback_models(settings: Any, model: str) -> list[str]:
    """The models Anthropic may substitute for `model` on a refusal ([] when server-side
    fallback is off or the model has none)."""
    mid = _anthropic_id(model)
    if not mid or mid not in SERVER_FALLBACK_MODELS:
        return []
    if not getattr(settings, "anthropic_server_fallback", True):
        return []
    return [m for m in SERVER_FALLBACK_TARGETS if m != model]


class ModelRefused(Exception):  # noqa: N818 - reads as the event it is
    """The model declined the request (stop_reason "refusal"). Not transient: retrying the
    same request on the same model gets the same answer. The category (cyber, bio, ...)
    is kept; the explanation is not (it may echo the request)."""

    def __init__(self, model: str, category: str | None) -> None:
        super().__init__(f"{model} declined the request"
                         + (f" (category: {category})" if category else ""))
        self.model = model
        self.category = category


# ============================================================================
# S3 Runtime implements below this line.
# ============================================================================

import contextvars  # noqa: E402
import logging  # noqa: E402
import random  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from collections.abc import Callable  # noqa: E402
from typing import TypeVar  # noqa: E402

from langchain_core.messages import SystemMessage  # noqa: E402

_log = logging.getLogger(__name__)

_T = TypeVar("_T")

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

# V5 S4 defaults used by make_llm (Settings has no fields for them; see decisions).
DEFAULT_LLM_TIMEOUT_S = 120.0  # wall-clock ceiling for ONE provider request
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BASE_DELAY_S = 1.0
DEFAULT_MAX_DELAY_S = 30.0
DEFAULT_JITTER = 0.25  # each backoff delay is stretched by up to +25 %, at random


class LLMTimeoutError(TimeoutError):
    """One provider request ran past its per-call timeout (transient: retried)."""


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


def backoff_delay(
    attempt: int,
    *,
    base_delay_s: float,
    max_delay_s: float = DEFAULT_MAX_DELAY_S,
    jitter: float = 0.0,
    rand: Callable[[], float] = random.random,
) -> float:
    """Exponential backoff for retry number `attempt` (1-based): base * 2^(attempt-1),
    capped at max_delay_s, then stretched by up to `jitter` (a fraction) at random so many
    callers hitting one rate limit do not retry in lock step."""
    delay = min(base_delay_s * (2 ** (attempt - 1)), max_delay_s)
    if jitter > 0:
        delay *= 1.0 + jitter * rand()
    return delay


def retry_call(
    fn: Callable[[], _T],
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_delay_s: float = DEFAULT_BASE_DELAY_S,
    max_delay_s: float = DEFAULT_MAX_DELAY_S,
    jitter: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
    retryable: Callable[[BaseException], bool] = is_transient,
    label: str = "call",
) -> _T:
    """Call fn(); retry errors `retryable` accepts with exponential backoff + jitter, at
    most max_attempts calls in all. Re-raises the last error (or a non-retryable one at
    once). Logs only the error TYPE: provider messages can echo request details."""
    attempt = 1
    while True:
        try:
            return fn()
        except Exception as exc:
            if attempt >= max_attempts or not retryable(exc):
                raise
            delay = backoff_delay(attempt, base_delay_s=base_delay_s,
                                  max_delay_s=max_delay_s, jitter=jitter)
            _log.warning("transient error (%s) in %s, attempt %d/%d, retrying in %.1fs",
                         type(exc).__name__, label, attempt, max_attempts, delay)
            sleep(delay)
            attempt += 1


def call_with_timeout(fn: Callable[[], _T], timeout_s: float | None) -> _T:
    """Run fn() with a wall-clock ceiling. On timeout raise LLMTimeoutError (transient).

    The call runs on a daemon thread (a blocked socket cannot be interrupted from Python),
    so an abandoned request never keeps the process alive; context vars (trace context)
    are copied into it. timeout_s None or <= 0 calls fn() inline."""
    if not timeout_s or timeout_s <= 0:
        return fn()
    box: dict[str, Any] = {}
    done = threading.Event()
    ctx = contextvars.copy_context()

    def target() -> None:
        try:
            box["value"] = ctx.run(fn)
        except BaseException as exc:  # noqa: BLE001 - handed to the caller below
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=target, name="aicorp-llm-call", daemon=True).start()
    if not done.wait(timeout_s):
        raise LLMTimeoutError(f"LLM request exceeded {timeout_s:g}s")
    if "error" in box:
        raise box["error"]
    return box["value"]


def supports_prompt_cache(model: str) -> bool:
    """Provider prompt caching is wired for Anthropic models (cache_control blocks)."""
    return model.split(":", 1)[0].strip().lower() == "anthropic"


def with_prompt_cache(model: str, messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    """Part C 2.16 item 2: mark the long shared prefix for provider prompt caching.

    For "anthropic:" models the LAST leading system message becomes a content block with
    cache_control {"type": "ephemeral"} (langchain-anthropic passes content blocks through
    to the Messages API; the cached prefix is tools + system). Every other provider gets
    the messages unchanged (OpenAI and Gemini cache long prefixes automatically).
    The input list is never mutated."""
    out = list(messages)
    if not supports_prompt_cache(model):
        return out
    last_system = -1
    for i, m in enumerate(out):
        if not isinstance(m, SystemMessage):
            break
        last_system = i
    if last_system < 0:
        return out
    sys_msg = out[last_system]
    content = sys_msg.content
    if isinstance(content, str):
        if not content:
            return out
        blocks: list[Any] = [{"type": "text", "text": content,
                              "cache_control": {"type": "ephemeral"}}]
    else:
        blocks = [dict(b) if isinstance(b, dict) else {"type": "text", "text": str(b)}
                  for b in content]
        if not blocks:
            return out
        blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
    out[last_system] = sys_msg.model_copy(update={"content": blocks})
    return out


def cache_read_tokens(msg: AIMessage) -> int:
    """Prompt-cache read tokens the provider reported (0 when unknown). The frozen Usage
    model has no field for it yet (change request), so it stays on
    message.usage_metadata["input_token_details"]["cache_read"]."""
    meta = msg.usage_metadata or {}
    details = meta.get("input_token_details") or {}
    try:
        return int(details.get("cache_read", 0) or 0)
    except (TypeError, ValueError):
        return 0


class LangChainLLM:
    """Real provider-agnostic client via langchain `init_chat_model`.

    - model strings are "provider:model" (e.g. "anthropic:claude-haiku-5-5").
    - cache one chat model per model string; bind_tools(tools) when tools is non-empty.
    - usage from AIMessage.usage_metadata (input_tokens / output_tokens), 0 if missing.
    - retry transient errors with exponential backoff (+ optional jitter), max_attempts
      calls in all; each call has a wall-clock timeout (timeout_s, None = none) that
      counts as a transient error.
    - V5: provider prompt caching of the shared system prefix (Anthropic models).
    - max_tokens (settings.max_tokens_per_call) caps every reply's output tokens, so the
      ledger's worst-case reservation holds.
    """

    def __init__(
        self,
        *,
        max_tokens: int | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay_s: float = DEFAULT_BASE_DELAY_S,
        max_delay_s: float = DEFAULT_MAX_DELAY_S,
        jitter: float = 0.0,
        timeout_s: float | None = None,
        prompt_cache: bool = True,
        sleep: Callable[[float], None] = time.sleep,
        settings: Any = None,
    ) -> None:
        # Settings (optional): Claude models read the owner's credential from settings.home,
        # the per-role effort from settings.role_effort and settings.anthropic_server_fallback.
        self.settings = settings
        self.max_tokens = max_tokens
        self.max_attempts = max_attempts
        self.base_delay_s = base_delay_s
        self.max_delay_s = max_delay_s
        self.jitter = jitter
        self.timeout_s = timeout_s
        self.prompt_cache = prompt_cache
        self._sleep = sleep
        self._models: dict[str, Any] = {}
        self._lock = threading.Lock()

    def _effort(self, role: str) -> str | None:
        table = getattr(self.settings, "role_effort", None) or {}
        return table.get(role) or table.get("default")

    def _chat_model(self, model: str, role: str = "") -> Any:
        mid = _anthropic_id(model)
        effort = self._effort(role) if mid else None
        key = f"{model}|{effort or ''}"
        with self._lock:
            if key not in self._models:
                if mid and self.settings is not None:
                    self._models[key] = anthropic_chat_model(
                        mid, settings=self.settings, max_tokens=self.max_tokens,
                        effort=effort)
                else:
                    from langchain.chat_models import init_chat_model

                    # Provider packages read their own API keys from the environment.
                    kwargs: dict[str, Any] = {}
                    if self.max_tokens is not None:
                        kwargs["max_tokens"] = self.max_tokens
                    if model.startswith("openai:") and self.settings is not None:
                        # The OpenAI key saved in the Connect panel (env var first).
                        from aicorp import openai_credentials

                        api_key, _ = openai_credentials.resolve_api_key(self.settings.home)
                        if api_key:
                            kwargs["api_key"] = api_key
                    self._models[key] = init_chat_model(model, **kwargs)
            return self._models[key]

    def call(
        self,
        agent: AgentSpec,
        messages: Sequence[BaseMessage],
        tools: Sequence[dict[str, Any]],
    ) -> LLMResponse:
        chat = self._chat_model(agent.model, agent.role)
        runnable = chat.bind_tools(list(tools)) if tools else chat
        prepared = (with_prompt_cache(agent.model, messages) if self.prompt_cache
                    else list(messages))

        def once() -> Any:
            return call_with_timeout(lambda: runnable.invoke(list(prepared)), self.timeout_s)

        msg: Any = retry_call(
            once, max_attempts=self.max_attempts, base_delay_s=self.base_delay_s,
            max_delay_s=self.max_delay_s, jitter=self.jitter, sleep=self._sleep,
            label=f"LLM call to {agent.model}",
        )
        if not isinstance(msg, AIMessage):
            msg = AIMessage(content=getattr(msg, "content", str(msg)))
        rmeta = msg.response_metadata or {}
        msg = _clean_fallback_blocks(msg)
        if rmeta.get("stop_reason") == "refusal":
            details = rmeta.get("stop_details") or {}
            category = details.get("category") if isinstance(details, dict) else None
            raise ModelRefused(agent.model, category)
        meta = msg.usage_metadata or {}
        usage = Usage(
            tokens_in=int(meta.get("input_tokens", 0) or 0),
            tokens_out=int(meta.get("output_tokens", 0) or 0),
        )
        if (read := cache_read_tokens(msg)) > 0:
            _log.debug("prompt cache read %d tokens for %s", read, agent.model)
        # Anthropic's server-side fallback: another model answered; bill at its rate.
        served = str(rmeta.get("model_name") or rmeta.get("model") or "")
        mid = _anthropic_id(agent.model)
        if mid and served and not served.startswith(mid):
            return LLMResponse(message=msg, usage=usage, model=f"anthropic:{served}",
                               fallback_from=agent.model)
        return LLMResponse(message=msg, usage=usage, model=agent.model)


class FallbackLLM:
    """Graceful degradation (V5 S4): call the primary client (which already retried
    transient errors); if it still fails, ask `fallback_model` once through the same
    client. The answer carries model=<fallback model> and fallback_from=<primary model>,
    so governed_call prices it at the fallback's rate and emits llm.fallback.
    When both fail the PRIMARY error is raised (the fallback's is chained as context)."""

    def __init__(self, primary: LLMClient, fallback_model: str,
                 before_fallback: Callable[[AgentSpec], None] | None = None) -> None:
        self.primary = primary
        self.fallback_model = fallback_model
        # build_services sets this to the governance gate, so a kill (or an exhausted
        # budget) between the failed primary and the fallback stops the fallback call.
        self.before_fallback = before_fallback

    def call(
        self,
        agent: AgentSpec,
        messages: Sequence[BaseMessage],
        tools: Sequence[dict[str, Any]],
    ) -> LLMResponse:
        try:
            return self.primary.call(agent, messages, tools)
        except Exception as primary_exc:
            if agent.model == self.fallback_model:
                raise
            _log.warning("model %s failed (%s); falling back to %s", agent.model,
                         type(primary_exc).__name__, self.fallback_model)
            if self.before_fallback is not None:
                self.before_fallback(agent)  # raises Halted / TurnAborted
            substitute = agent.model_copy(update={"model": self.fallback_model})
            try:
                resp = self.primary.call(substitute, messages, tools)
            except Exception as fallback_exc:
                raise primary_exc from fallback_exc
            return resp.model_copy(update={"model": self.fallback_model,
                                           "fallback_from": agent.model})


SERVER_FALLBACK_BETA = "server-side-fallback-2026-07-01"


def _clean_fallback_blocks(msg: AIMessage) -> AIMessage:
    """A server-side fallback leaves a `fallback` block in the reply, which must be echoed
    back in place on later turns. The SDK dump adds Python-only keys (`from_`, null
    fields) the API does not accept; keep the wire shape {type, from, to[, trigger]}."""
    content = msg.content
    if not isinstance(content, list) or not any(
            isinstance(b, dict) and b.get("type") == "fallback" for b in content):
        return msg
    cleaned: list[Any] = []
    for b in content:
        if isinstance(b, dict) and b.get("type") == "fallback":
            block: dict[str, Any] = {"type": "fallback",
                                     "from": b.get("from") or b.get("from_"),
                                     "to": b.get("to")}
            if b.get("trigger") is not None:
                block["trigger"] = b["trigger"]
            cleaned.append(block)
        else:
            cleaned.append(b)
    return msg.model_copy(update={"content": cleaned})


def anthropic_chat_model(model_id: str, *, settings: Any, max_tokens: int | None,
                         effort: str | None, client: Any = None) -> Any:
    """A ChatAnthropic for a Claude model with the owner's Console credential.

    - Credential: aicorp.credentials (env key > saved key > `ant auth login` profile). A
      profile has no key to pass, so the chat model gets an SDK client that discovers it.
    - Adaptive thinking with an effort level per role (current models reject manual
      thinking budgets and sampling parameters; neither is sent).
    - Server-side fallback (`fallbacks: "default"`) on models that support it, unless
      settings.anthropic_server_fallback is False.
    `client` (tests): an Anthropic SDK client to use instead of building one."""
    from langchain_anthropic import ChatAnthropic

    from aicorp import credentials

    home = getattr(settings, "home", None)
    key, method = (None, "test") if client is not None else credentials.resolve_api_key(home)
    if method == "none":
        raise credentials.CredentialError(
            "no Claude Console credential: connect your Claude account in the office UI "
            "(or run `aicorp account set-key`, or set ANTHROPIC_API_KEY)")
    kwargs: dict[str, Any] = {"model": model_id, "thinking": {"type": "adaptive"}}
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    if effort:
        kwargs["effort"] = effort
    if (model_id in SERVER_FALLBACK_MODELS
            and getattr(settings, "anthropic_server_fallback", True)):
        kwargs["betas"] = [SERVER_FALLBACK_BETA]
        kwargs["model_kwargs"] = {"fallbacks": "default"}
    chat = ChatAnthropic(**kwargs)
    # Always the official SDK client built here (current API version, the SDK's own
    # credential chain incl. `ant` profiles), never one ChatAnthropic builds from a key
    # field. Retries stay in retry_call. Primes ChatAnthropic's cached `_client`.
    if client is None:
        client = credentials.anthropic_client(home, max_retries=0)
    chat.__dict__["_client"] = client
    return chat


class RoutingLLM:
    """Sends each call to the client for its model's provider: "chatgpt:" models run on the
    owner's ChatGPT plan, "claude-plan:" models on the owner's Claude plan through the Claude
    Code CLI, everything else through LangChain."""

    def __init__(self, default: LLMClient, routes: dict[str, LLMClient]) -> None:
        self.default = default
        self.routes = routes

    def route(self, model: str) -> LLMClient:
        for prefix, client in self.routes.items():
            if model.startswith(prefix):
                return client
        return self.default

    def call(self, agent: AgentSpec, messages: Sequence[BaseMessage],
             tools: Sequence[dict[str, Any]]) -> LLMResponse:
        return self.route(agent.model).call(agent, messages, tools)


def make_llm(settings: Any) -> LLMClient:
    """The real client for build_services (V5 S4): LangChainLLM with
    settings.max_tokens_per_call, retries with backoff + jitter and a per-call timeout;
    wrapped by FallbackLLM when settings.fallback_model is set, and by the response cache
    (runtime/cache.py, outermost) when settings.llm_cache_dir is set. With neither, the
    plain LangChainLLM is returned."""
    from aicorp.runtime.chatgpt_llm import PREFIX as CHATGPT_PREFIX
    from aicorp.runtime.chatgpt_llm import ChatGPTPlanLLM
    from aicorp.runtime.claude_plan_llm import PREFIX as CLAUDE_PLAN_PREFIX
    from aicorp.runtime.claude_plan_llm import ClaudePlanLLM

    client: LLMClient = RoutingLLM(
        LangChainLLM(
            max_tokens=settings.max_tokens_per_call,
            jitter=DEFAULT_JITTER,
            timeout_s=DEFAULT_LLM_TIMEOUT_S,
            settings=settings,
        ),
        {CHATGPT_PREFIX: ChatGPTPlanLLM(settings),
         CLAUDE_PLAN_PREFIX: ClaudePlanLLM(settings)},
    )
    fallback = getattr(settings, "fallback_model", None)
    if fallback:
        client = FallbackLLM(client, fallback)
    cache_dir = getattr(settings, "llm_cache_dir", None)
    if cache_dir:
        from aicorp.runtime.cache import CachedLLM, FileResponseCache

        client = CachedLLM(client, FileResponseCache(cache_dir))
    return client
