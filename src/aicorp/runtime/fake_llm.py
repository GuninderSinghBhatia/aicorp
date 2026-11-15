"""Scripted fake LLM for tests and offline demos. FROZEN CONTRACT (Phase 0).

Builder's call: lives in the package (not only tests/) so `aicorp run --fake` can demo the
whole flow without API keys. tests/fakes.py re-exports it.

Usage:
    llm = FakeLLM({
        "ceo": [tool_call("propose_org", {...}), tool_call("send_memo", {...}), ...],
        "builder": [tool_call("write_file", {...}), text("done")],
    })

Responses are keyed by agent NAME first, then agent ROLE. Each call pops the next
scripted response for that key. When a script is exhausted the fake returns a plain
text "Nothing more to do." message (no tool calls), which ends an agent's turn.
A script item may also be a callable (agent, messages) -> AIMessage for dynamic replies.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage
from ulid import ULID

from aicorp.config import FAKE_MODEL
from aicorp.models.budget import Usage
from aicorp.models.org import AgentSpec
from aicorp.runtime.llm import LLMResponse

ScriptItem = AIMessage | Callable[[AgentSpec, Sequence[BaseMessage]], AIMessage]

# Fixed per-call usage so dollar math in tests is predictable:
# with FAKE_MODEL prices ($1 in / $2 out per 1M tokens) one call costs $0.002.
FAKE_TOKENS_IN = 1000
FAKE_TOKENS_OUT = 500


def tool_call(name: str, args: dict[str, Any], *more: tuple[str, dict[str, Any]]) -> AIMessage:
    """AIMessage that calls one tool (or several: pass extra (name, args) tuples)."""
    calls = [(name, args), *more]
    return AIMessage(
        content="",
        tool_calls=[{"name": n, "args": a, "id": f"call_{ULID()}"} for n, a in calls],
    )


def text(content: str) -> AIMessage:
    """AIMessage with no tool calls (ends the agent's turn)."""
    return AIMessage(content=content)


class FakeLLM:
    def __init__(
        self,
        scripts: dict[str, list[ScriptItem]] | None = None,
        *,
        usage: Usage | None = None,
        model: str = FAKE_MODEL,
    ) -> None:
        self.scripts: dict[str, list[ScriptItem]] = {k: list(v) for k, v in (scripts or {}).items()}
        self.usage = usage or Usage(tokens_in=FAKE_TOKENS_IN, tokens_out=FAKE_TOKENS_OUT)
        self.model = model
        self.calls: list[tuple[str, list[BaseMessage], list[dict[str, Any]]]] = []
        self._lock = threading.Lock()

    def add(self, key: str, *items: ScriptItem) -> None:
        with self._lock:
            self.scripts.setdefault(key, []).extend(items)

    def call(
        self,
        agent: AgentSpec,
        messages: Sequence[BaseMessage],
        tools: Sequence[dict[str, Any]],
    ) -> LLMResponse:
        with self._lock:
            self.calls.append((agent.name, list(messages), list(tools)))
            # V3: side calls use identities like "ceo@meeting" (name AND role renamed), so
            # they never consume an agent's main script.
            queue = self.scripts.get(agent.name) or self.scripts.get(agent.role) or []
            item: ScriptItem | None = queue.pop(0) if queue else None
        if item is None:
            msg = text("Nothing more to do.")
        elif callable(item):
            msg = item(agent, messages)
        else:
            msg = item.model_copy(deep=True)
        return LLMResponse(message=msg, usage=self.usage, model=self.model)
