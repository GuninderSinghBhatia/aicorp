"""LLM response cache (Part C 2.16, V5 S4). FROZEN interface (Phase 0).

For tests and evals only (settings.llm_cache_dir / AICORP_LLM_CACHE); never on by default.
Key = sha256 of (model, canonical messages, canonical tool schemas). make_llm wires it
around the provider client. A cached hit returns LLMResponse with cached=True, the ORIGINAL
usage (so budgets and evals stay comparable) and is still charged by governed_call.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol

from langchain_core.messages import BaseMessage

from aicorp.runtime.llm import LLMResponse


class ResponseCache(Protocol):
    def key(self, model: str, messages: Sequence[BaseMessage],
            tools: Sequence[dict[str, Any]]) -> str: ...

    def get(self, key: str) -> LLMResponse | None: ...

    def put(self, key: str, response: LLMResponse) -> None: ...
