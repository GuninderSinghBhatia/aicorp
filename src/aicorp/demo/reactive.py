"""Helpers for reactive fake scripts (work modes, 2026-12-04).

The new work modes pause for the owner between versions and task batches; every owner
action builds a fresh FakeLLM in a new Services (api/runner.py), so a fixed queue of script
items would restart from the top. Reactive items instead read their prompt: what the inbox
says and how far the agent got in this turn.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from aicorp.models.org import AgentSpec

Step = Callable[[AgentSpec, Sequence[BaseMessage]], AIMessage]


def inbox_text(messages: Sequence[BaseMessage]) -> str:
    """Everything the agent was told this turn (system + human messages)."""
    return "\n".join(str(m.content) for m in messages if not isinstance(m, AIMessage)
                     and getattr(m, "type", "") != "tool")


def last_human(messages: Sequence[BaseMessage]) -> str:
    for m in reversed(messages):
        if isinstance(m, HumanMessage):
            return str(m.content)
    return ""


def steps_taken(messages: Sequence[BaseMessage]) -> int:
    """How many model replies the agent already gave in this turn."""
    return sum(isinstance(m, AIMessage) for m in messages)


def find_int(pattern: str, text: str, default: int = 0) -> int:
    found = re.findall(pattern, text)
    return int(found[-1]) if found else default


def repeat(step: Step, n: int = 400) -> list[Step]:
    return [step] * n
