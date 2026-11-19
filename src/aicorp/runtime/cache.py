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


# ============================================================================
# V5 S4 implements below this line.
# ============================================================================

import hashlib  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
from pathlib import Path  # noqa: E402

from langchain_core.messages import AIMessage  # noqa: E402
from ulid import ULID  # noqa: E402

from aicorp.models.budget import Usage  # noqa: E402
from aicorp.models.org import AgentSpec  # noqa: E402
from aicorp.redact import redact  # noqa: E402
from aicorp.runtime.llm import LLMClient  # noqa: E402

_log = logging.getLogger(__name__)

CACHE_FORMAT = 1
# Run, agent, memo, artifact and thread ids are ULIDs: they differ between two runs of the
# same eval task, so the key replaces them by their order of first appearance.
_ULID_RE = re.compile(r"\b[0-9A-HJKMNP-TV-Z]{26}\b")
_PLACEHOLDER_RE = re.compile(r"<id:\d+>")
_KEY_RE = re.compile(r"[0-9a-f]{64}")


class _IdMap:
    """Maps volatile ids (ULIDs, tool-call ids) to stable placeholders <id:N> and back."""

    def __init__(self) -> None:
        self.forward: dict[str, str] = {}

    def token(self, raw: str) -> str:
        if raw not in self.forward:
            self.forward[raw] = f"<id:{len(self.forward)}>"
        return self.forward[raw]

    def value(self, v: Any) -> Any:
        if isinstance(v, str):
            return _ULID_RE.sub(lambda m: self.token(m.group(0)), v)
        if isinstance(v, dict):
            return {str(k): self.value(x) for k, x in sorted(v.items(), key=lambda kv: str(kv[0]))}
        if isinstance(v, (list, tuple)):
            return [self.value(x) for x in v]
        return v

    def restore(self, v: Any) -> Any:
        back = {p: raw for raw, p in self.forward.items()}
        if isinstance(v, str):
            return _PLACEHOLDER_RE.sub(lambda m: back.get(m.group(0), m.group(0)), v)
        if isinstance(v, dict):
            return {k: self.restore(x) for k, x in v.items()}
        if isinstance(v, list):
            return [self.restore(x) for x in v]
        return v


def _canonical_message(m: BaseMessage, ids: _IdMap) -> dict[str, Any]:
    out: dict[str, Any] = {"type": m.type, "content": ids.value(m.content)}
    calls = getattr(m, "tool_calls", None)
    if calls:
        out["tool_calls"] = [
            {"name": c.get("name"), "args": ids.value(c.get("args") or {}),
             "id": ids.token(str(c.get("id") or ""))}
            for c in calls
        ]
    tool_call_id = getattr(m, "tool_call_id", None)
    if tool_call_id:
        out["tool_call_id"] = ids.token(str(tool_call_id))
    status = getattr(m, "status", None)
    if m.type == "tool" and status:
        out["status"] = status
    return out


def canonical_request(
    model: str, messages: Sequence[BaseMessage], tools: Sequence[dict[str, Any]]
) -> tuple[str, _IdMap]:
    """Canonical JSON of one request (sorted keys, volatile ids as placeholders)."""
    ids = _IdMap()
    body = {
        "v": CACHE_FORMAT,
        "model": model,
        "messages": [_canonical_message(m, ids) for m in messages],
        "tools": json.loads(json.dumps(list(tools), sort_keys=True, default=str)),
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":"), default=str), ids


class FileResponseCache:
    """File-based ResponseCache: one JSON file per key under `root` (<key[:2]>/<key>.json).

    - key = sha256(model, canonical messages, canonical tool schemas). Canonical means
      volatile ids (ULIDs, tool-call ids) are replaced by placeholders in order of first
      appearance, so the same eval task hits the cache across runs. The reply is stored
      with the same placeholders and filled in with the CURRENT request's ids on a hit (a
      cached reply that names a memo thread names this run's thread). The id map of a
      request lives on the calling thread between key() and get()/put().
    - stores only the reply (content, tool calls), its usage and model: never request
      headers, kwargs or API keys. A reply that looks like it holds a secret (redact()
      would change it) is not cached at all.
    - writes are atomic (temp file in the same directory + fsync + os.replace), so a crash
      or a concurrent writer never leaves a torn entry; unreadable entries are misses.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self._local = threading.local()

    def _maps(self) -> dict[str, _IdMap]:
        maps = getattr(self._local, "maps", None)
        if maps is None:
            maps = self._local.maps = {}
        return maps

    def key(self, model: str, messages: Sequence[BaseMessage],
            tools: Sequence[dict[str, Any]]) -> str:
        text, ids = canonical_request(model, messages, tools)
        key = hashlib.sha256(text.encode("utf-8")).hexdigest()
        maps = self._maps()
        maps.clear()  # one request in flight per thread
        maps[key] = ids
        return key

    def path(self, key: str) -> Path:
        if not _KEY_RE.fullmatch(key):
            raise ValueError("cache keys are sha256 hex digests")
        return self.root / key[:2] / f"{key}.json"

    def get(self, key: str) -> LLMResponse | None:
        p = self.path(key)
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if data.get("v") != CACHE_FORMAT:
                return None
            reply = self._maps().get(key, _IdMap()).restore(data["message"])
            calls = [{"name": c["name"], "args": c.get("args") or {}, "id": f"call_{ULID()}"}
                     for c in reply.get("tool_calls") or []]
            msg = AIMessage(content=reply.get("content", ""), tool_calls=calls)
            return LLMResponse(message=msg, usage=Usage(**data["usage"]),
                               model=str(data["model"]), cached=True)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            _log.warning("unreadable LLM cache entry %s; treated as a miss", p.name)
            return None

    def put(self, key: str, response: LLMResponse) -> None:
        ids = self._maps().pop(key, None) or _IdMap()
        msg = response.message
        reply = {
            "content": ids.value(msg.content),
            "tool_calls": [{"name": c["name"], "args": ids.value(c.get("args") or {})}
                           for c in msg.tool_calls],
        }
        data = {"v": CACHE_FORMAT, "model": response.model,
                "usage": response.usage.model_dump(), "message": reply}
        text = json.dumps(data, sort_keys=True, ensure_ascii=False)
        if redact(text) != text:
            _log.warning("LLM reply looks like it holds a secret; not cached")
            return
        p = self.path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=p.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, p)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


class CachedLLM:
    """LLMClient wrapper: answer from the response cache when possible (cached=True, the
    ORIGINAL usage, so governed_call still charges it), else call `inner` and store the
    reply. Fallback answers are not cached (they are not what agent.model would say)."""

    def __init__(self, inner: LLMClient, cache: ResponseCache) -> None:
        self.inner = inner
        self.cache = cache

    def call(
        self,
        agent: AgentSpec,
        messages: Sequence[BaseMessage],
        tools: Sequence[dict[str, Any]],
    ) -> LLMResponse:
        key = self.cache.key(agent.model, messages, tools)
        hit = self.cache.get(key)
        if hit is not None:
            return hit
        resp = self.inner.call(agent, messages, tools)
        if resp.fallback_from is None and not resp.cached:
            try:
                self.cache.put(key, resp)
            except OSError:
                _log.warning("could not write an LLM cache entry", exc_info=True)
        return resp
