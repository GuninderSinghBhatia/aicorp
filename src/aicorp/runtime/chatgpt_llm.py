"""Agent turns on the owner's ChatGPT plan (Sign in with ChatGPT).

Model strings are "chatgpt:<slug>" (a slug from the signed-in account's /v1/models list).
Requests follow the plan route's rules (developers.openai.com/siwc/token-sharing-open-source/
preview-limitations): Responses API at https://api.openai.com/v1 with the OAuth access token,
`store: false` and `stream: true`, system text in `instructions` (system message items are
rejected), the whole history in `input` (no previous_response_id), function tools grouped
in one namespace, and none of temperature / top_p / max_output_tokens / metadata / user.
A call counts only after `response.completed`; usage-limit failures are reported plainly.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage

from aicorp.models.budget import Usage
from aicorp.models.org import AgentSpec
from aicorp.runtime.llm import (
    DEFAULT_LLM_TIMEOUT_S,
    LLMResponse,
    call_with_timeout,
    content_text,
    retry_call,
)

PREFIX = "chatgpt:"
NAMESPACE = "corp"
NAMESPACE_DESCRIPTION = "AI Corporation tools: memos, files, shell, tests, hiring and repos."
USAGE_CODES = {"subscription_sharing_usage_limit_exceeded", "subscription_sharing_usage_unavailable"}


class ChatGPTUsageLimit(Exception):  # noqa: N818 - reads as the event it is
    """The ChatGPT plan's usage limit is reached (or plan use is unavailable). Not retried."""


class ChatGPTStreamIncomplete(ConnectionError):
    """The stream ended without response.completed (transient: retried)."""


class ChatGPTResponseFailed(Exception):  # noqa: N818
    """The Responses API reported failed / incomplete for another reason."""


def _to_input(messages: Sequence[BaseMessage]) -> tuple[str, list[dict[str, Any]]]:
    """(instructions, input items) from LangChain messages."""
    instructions: list[str] = []
    items: list[dict[str, Any]] = []
    for m in messages:
        text = content_text(m.content)
        if isinstance(m, SystemMessage):
            if text:
                instructions.append(text)
        elif isinstance(m, ToolMessage):
            items.append({"type": "function_call_output", "call_id": m.tool_call_id, "output": text})
        elif isinstance(m, AIMessage):
            if text:
                items.append({"role": "assistant", "content": text})
            for tc in m.tool_calls or []:
                items.append({"type": "function_call", "call_id": tc["id"], "name": tc["name"],
                              "arguments": json.dumps(tc.get("args") or {}), "namespace": NAMESPACE})
        elif isinstance(m, HumanMessage):
            items.append({"role": "user", "content": text})
        else:
            items.append({"role": "user", "content": text})
    return "\n\n".join(instructions), items


def _to_tools(tools: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    fns = []
    for t in tools:
        f = t.get("function", t)
        fn = {"type": "function", "name": f["name"]}
        if f.get("description"):
            fn["description"] = f["description"]
        if f.get("parameters"):
            fn["parameters"] = f["parameters"]
        fns.append(fn)
    return [{"type": "namespace", "name": NAMESPACE, "description": NAMESPACE_DESCRIPTION,
             "tools": fns}] if fns else []


def _parse(response: Any) -> tuple[AIMessage, Usage]:
    text: list[str] = []
    calls: list[dict[str, Any]] = []
    for item in getattr(response, "output", None) or []:
        kind = getattr(item, "type", "")
        if kind == "message":
            for part in getattr(item, "content", None) or []:
                if getattr(part, "type", "") == "output_text":
                    text.append(getattr(part, "text", "") or "")
        elif kind == "function_call":
            try:
                args = json.loads(getattr(item, "arguments", "") or "{}")
            except ValueError:
                args = {}
            calls.append({"name": item.name, "args": args if isinstance(args, dict) else {},
                          "id": item.call_id, "type": "tool_call"})
    usage = getattr(response, "usage", None)
    return (AIMessage(content="".join(text), tool_calls=calls),
            Usage(tokens_in=int(getattr(usage, "input_tokens", 0) or 0),
                  tokens_out=int(getattr(usage, "output_tokens", 0) or 0)))


class ChatGPTPlanLLM:
    """LLMClient for "chatgpt:" models. `auth` has access_token() (aicorp.chatgpt.ChatGPTAuth);
    `client_factory(token)` builds the OpenAI client (tests inject a fake transport)."""

    def __init__(self, settings: Any, *, auth: Any = None,
                 client_factory: Callable[[str], Any] | None = None,
                 timeout_s: float | None = DEFAULT_LLM_TIMEOUT_S,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.settings = settings
        self._auth = auth
        self._factory = client_factory or self._default_client
        self.timeout_s = timeout_s
        self._sleep = sleep

    @property
    def auth(self) -> Any:
        if self._auth is None:
            from aicorp.chatgpt import auth_for

            self._auth = auth_for(self.settings.home)
        return self._auth

    @staticmethod
    def _default_client(token: str) -> Any:
        import openai

        from aicorp.chatgpt import RESOURCE

        return openai.OpenAI(api_key=token, base_url=RESOURCE, max_retries=0)

    def call(self, agent: AgentSpec, messages: Sequence[BaseMessage],
             tools: Sequence[dict[str, Any]]) -> LLMResponse:
        slug = agent.model[len(PREFIX):] if agent.model.startswith(PREFIX) else agent.model
        instructions, items = _to_input(messages)
        request: dict[str, Any] = {"model": slug, "input": items, "store": False, "stream": True}
        if instructions:
            request["instructions"] = instructions
        if tools:
            request["tools"] = _to_tools(tools)

        def once() -> Any:
            client = self._factory(self.auth.access_token())
            return call_with_timeout(lambda: self._stream(client, request), self.timeout_s)

        response = retry_call(once, sleep=self._sleep, label=f"ChatGPT call to {slug}")
        message, usage = _parse(response)
        return LLMResponse(message=message, usage=usage, model=agent.model)

    @staticmethod
    def _stream(client: Any, request: dict[str, Any]) -> Any:
        stream = client.responses.create(**request)
        try:
            for event in stream:
                kind = getattr(event, "type", "")
                if kind == "response.completed":
                    return event.response
                if kind in ("response.failed", "response.incomplete", "error"):
                    resp = getattr(event, "response", None)
                    err = getattr(resp, "error", None) if resp is not None else event
                    code = str(getattr(err, "code", "") or kind)
                    if code in USAGE_CODES:
                        raise ChatGPTUsageLimit(
                            "your ChatGPT plan's usage limit is reached (or plan use is "
                            "unavailable): see ChatGPT Settings > Usage")
                    raise ChatGPTResponseFailed(f"ChatGPT request {kind.split('.')[-1]} ({code})")
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()
        raise ChatGPTStreamIncomplete("the ChatGPT stream ended before response.completed")
