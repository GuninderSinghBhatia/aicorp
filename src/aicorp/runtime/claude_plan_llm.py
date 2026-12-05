"""Agent turns on the owner's Claude plan through the Claude Code CLI (personal use only;
see aicorp/claude_plan.py for what this is and why it is not approved by Anthropic).

One agent turn = one `claude -p` process, stateless like the ChatGPT client: the whole
conversation is sent each time.
- System messages plus a tool section go into a system prompt file (`--system-prompt-file`,
  which replaces Claude Code's own prompt); the transcript goes on stdin.
- Claude Code runs nothing: `--tools ""`, `--strict-mcp-config`, `--setting-sources ""`,
  `--safe-mode` (no CLAUDE.md, hooks, plugins or skills), `--no-session-persistence`, and an
  empty working directory under <home>.
- The reply is structured output (`--json-schema`): {"text", "tool_calls": [{name, args}]}.
  Tool calls come back to AI Corp, which runs them through its own gate like any other model.
- Plan usage is not billed per token. Usage is still reported, and governed_call charges it
  at the matching Claude API list price (settings.price_for), so budgets keep capping work.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage

from aicorp import claude_plan
from aicorp.models.budget import Usage
from aicorp.models.org import AgentSpec
from aicorp.redact import redact
from aicorp.runtime.llm import LLMResponse, LLMTimeoutError, content_text, retry_call

PREFIX = claude_plan.PREFIX
CALL_TIMEOUT_S = 600.0  # one CLI turn: start-up, thinking and the reply
MAX_SCHEMA_CHARS = 12_000  # past this the schema leaves tool arguments unchecked (Windows argv)

TOOL_GUIDE = """## How to act
Answer with exactly one call to the StructuredOutput tool and nothing else. The actions
listed below are NOT tools: never call one by name (that fails and wastes a turn).
To take an action, put it in the
`tool_calls` list of your structured output: {"name": <action name>, "args": {...}}. The
company runs each listed action and shows you the result on your next turn, so list it even
though you cannot see it happen yet. Put words meant for a reader in `text`. You may list
several actions in one reply. When you need no action, leave `tool_calls` empty."""


class ClaudePlanUsageLimit(Exception):  # noqa: N818 - reads as the event it is
    """The Claude plan's usage limit is reached. Not retried."""


class ClaudePlanNotSignedIn(Exception):  # noqa: N818
    """Claude Code is not signed in on this computer. Not retried."""


class ClaudePlanTransient(ConnectionError):
    """Overloaded / server error from the CLI (transient: retried)."""


class ClaudePlanFailed(Exception):  # noqa: N818
    """The CLI failed for another reason."""


_LIMIT_RE = re.compile(r"usage limit|limit reached|rate.?limit|too many requests|out of (extra )?usage",
                       re.IGNORECASE)
_LOGIN_RE = re.compile(r"not logged in|please run /login|invalid api key|oauth token", re.IGNORECASE)
_TRANSIENT_RE = re.compile(r"overloaded|internal server error|api error: 5\d\d|timed? ?out",
                           re.IGNORECASE)

_slots_lock = threading.Lock()
_slots: dict[int, threading.BoundedSemaphore] = {}


def _slot(n: int) -> threading.BoundedSemaphore:
    """One process-wide semaphore per concurrency level (normally just 1)."""
    with _slots_lock:
        return _slots.setdefault(n, threading.BoundedSemaphore(max(1, n)))


# ---------------------------------------------------------------- request building


def _tool_fn(t: dict[str, Any]) -> dict[str, Any]:
    return t.get("function", t)


def system_prompt(messages: Sequence[BaseMessage], tools: Sequence[dict[str, Any]]) -> str:
    parts = [content_text(m.content) for m in messages if isinstance(m, SystemMessage)]
    parts = [p for p in parts if p]
    if tools:
        lines = [TOOL_GUIDE, "", "## Actions you can request (via tool_calls)"]
        for t in tools:
            f = _tool_fn(t)
            lines.append(f"### {f['name']}")
            if f.get("description"):
                lines.append(str(f["description"]))
            lines.append("Arguments (JSON Schema): "
                         + json.dumps(f.get("parameters") or {"type": "object"}, sort_keys=True))
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def transcript(messages: Sequence[BaseMessage]) -> str:
    """The conversation (everything but system messages), oldest first, as tagged text."""
    out = ["The conversation so far, oldest first. Write the next assistant turn as your "
           "structured output (actions go in its tool_calls list)."]
    for m in messages:
        if isinstance(m, SystemMessage):
            continue
        text = content_text(m.content)
        if isinstance(m, ToolMessage):
            out.append(f'<tool_result id="{m.tool_call_id}">\n{text}\n</tool_result>')
        elif isinstance(m, AIMessage):
            body = [text] if text else []
            for tc in m.tool_calls or []:
                body.append(f'<tool_call id="{tc.get("id", "")}" name="{tc["name"]}">'
                            f'{json.dumps(tc.get("args") or {}, sort_keys=True)}</tool_call>')
            out.append("<assistant>\n" + "\n".join(body) + "\n</assistant>")
        elif isinstance(m, HumanMessage):
            out.append(f"<user>\n{text}\n</user>")
        else:
            out.append(f"<user>\n{text}\n</user>")
    return "\n\n".join(out)


def _hoist_defs(tool: str, params: dict[str, Any], defs: dict[str, Any]) -> dict[str, Any]:
    """A tool's parameters with its `$defs` moved into `defs` as `<tool>__<name>`.

    Nested under `args`, a pydantic schema's `#/$defs/X` would resolve from the reply
    schema's root, where it does not exist (Claude Code then refuses the schema)."""
    own = params.get("$defs") or {}
    prefix = "#/$defs/"

    def fix(node: Any) -> Any:
        if isinstance(node, dict):
            out = {k: fix(v) for k, v in node.items() if k != "$defs"}
            ref = out.get("$ref")
            if isinstance(ref, str) and ref.startswith(prefix) and ref[len(prefix):] in own:
                out["$ref"] = f"{prefix}{tool}__{ref[len(prefix):]}"
            return out
        if isinstance(node, list):
            return [fix(v) for v in node]
        return node

    for name, sub in own.items():
        defs[f"{tool}__{name}"] = fix(sub)
    return fix(params)


def reply_schema(tools: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """{"text", "tool_calls"}; each call's args checked against its tool's own schema while
    the whole schema stays short enough for a command line."""
    names = [_tool_fn(t)["name"] for t in tools]
    defs: dict[str, Any] = {}
    if not names:
        calls: dict[str, Any] = {"type": "array", "maxItems": 0, "items": {"type": "object"}}
    else:
        per_tool = [{"type": "object",
                     "properties": {"name": {"const": _tool_fn(t)["name"]},
                                    "args": _hoist_defs(_tool_fn(t)["name"],
                                                        _tool_fn(t).get("parameters")
                                                        or {"type": "object"}, defs)},
                     "required": ["name", "args"]} for t in tools]
        calls = {"type": "array", "items": {"anyOf": per_tool}}
        if len(json.dumps([calls, defs])) > MAX_SCHEMA_CHARS:
            defs = {}
            calls = {"type": "array", "items": {
                "type": "object",
                "properties": {"name": {"type": "string", "enum": names},
                               "args": {"type": "object"}},
                "required": ["name", "args"]}}
    schema: dict[str, Any] = {"type": "object",
                              "properties": {"text": {"type": "string"}, "tool_calls": calls},
                              "required": ["text", "tool_calls"]}
    if defs:
        schema["$defs"] = defs
    return schema


# ---------------------------------------------------------------- reply parsing


def _usage(data: dict[str, Any]) -> Usage:
    u = data.get("usage") or {}

    def n(key: str) -> int:
        try:
            return int(u.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    return Usage(tokens_in=n("input_tokens") + n("cache_creation_input_tokens")
                 + n("cache_read_input_tokens"),
                 tokens_out=n("output_tokens"))


def _short(text: str, limit: int = 200) -> str:
    text = redact(" ".join(str(text).split()))
    return text if len(text) <= limit else text[:limit] + "..."


def check_errors(data: dict[str, Any], *, returncode: int, stderr: str) -> None:
    """Raise the right exception for a failed CLI turn (nothing when it succeeded)."""
    result = str(data.get("result") or "")
    failed = bool(data.get("is_error")) or (returncode != 0 and not data)
    if not failed:
        return
    status = data.get("api_error_status")
    said = f"{result}\n{stderr}"
    if _LOGIN_RE.search(said) or status in (401, 403):
        raise ClaudePlanNotSignedIn(
            "Claude Code is not signed in on this computer: run `claude auth login` in a "
            "terminal, then try again")
    if status == 429 or _LIMIT_RE.search(said):
        raise ClaudePlanUsageLimit(
            "your Claude plan's usage limit is reached: wait for it to reset (see "
            "claude.ai Settings > Usage), or move these seats to Console / API models")
    if (isinstance(status, int) and status >= 500) or _TRANSIENT_RE.search(said):
        raise ClaudePlanTransient(f"Claude Code reported a server problem ({status or 'overloaded'})")
    raise ClaudePlanFailed(f"Claude Code failed: {_short(result or stderr) or f'exit code {returncode}'}")


def parse_reply(data: dict[str, Any], tool_names: set[str]) -> AIMessage:
    out = data.get("structured_output")
    if not isinstance(out, dict):
        # No structured reply (it gave up on the schema): keep its words, no tool calls.
        return AIMessage(content=str(data.get("result") or ""))
    calls = []
    for c in out.get("tool_calls") or []:
        if not isinstance(c, dict) or c.get("name") not in tool_names:
            continue
        args = c.get("args")
        calls.append({"name": c["name"], "args": args if isinstance(args, dict) else {},
                      "id": f"call_{uuid.uuid4().hex[:24]}", "type": "tool_call"})
    return AIMessage(content=str(out.get("text") or ""), tool_calls=calls)


# ---------------------------------------------------------------- the client

Runner = Callable[..., Any]  # subprocess.run's signature (tests inject a fake)


class ClaudePlanLLM:
    """LLMClient for "claude-plan:" models. `runner` (tests) replaces subprocess.run."""

    def __init__(self, settings: Any, *, runner: Runner | None = None,
                 cli: str | None = None, timeout_s: float = CALL_TIMEOUT_S,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.settings = settings
        self._run = runner or subprocess.run
        self._cli = cli
        self.timeout_s = timeout_s
        self._sleep = sleep

    def _effort(self, role: str) -> str | None:
        table = getattr(self.settings, "role_effort", None) or {}
        return table.get(role) or table.get("default")

    def _workdir(self) -> Path:
        home = getattr(self.settings, "home", None)
        d = (Path(home) if home else Path(tempfile.gettempdir())) / "claude-plan"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def command(self, agent: AgentSpec, schema: dict[str, Any], prompt_file: Path) -> list[str]:
        cli = self._cli or claude_plan.cli_path()
        if not cli:
            raise ClaudePlanNotSignedIn(
                "Claude Code (`claude`) is not installed on this computer: install it from "
                f"{claude_plan.INSTALL_URL}, run `claude auth login`, then try again")
        cmd = [cli, "-p", "--output-format", "json",
               "--model", claude_plan.anthropic_model(agent.model),
               "--tools", "", "--strict-mcp-config", "--setting-sources", "",
               "--safe-mode", "--no-session-persistence", "--disable-slash-commands",
               "--system-prompt-file", str(prompt_file),
               "--json-schema", json.dumps(schema, separators=(",", ":"))]
        if effort := self._effort(agent.role):
            cmd += ["--effort", effort]
        return cmd

    def call(self, agent: AgentSpec, messages: Sequence[BaseMessage],
             tools: Sequence[dict[str, Any]]) -> LLMResponse:
        schema = reply_schema(tools)
        sys_text = system_prompt(messages, tools)
        stdin = transcript(messages)
        names = {_tool_fn(t)["name"] for t in tools}
        workdir = self._workdir()

        def once() -> dict[str, Any]:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md",
                                             dir=workdir, delete=False) as fh:
                fh.write(sys_text)
                prompt_file = Path(fh.name)
            try:
                return self._turn(self.command(agent, schema, prompt_file), stdin, workdir)
            finally:
                prompt_file.unlink(missing_ok=True)

        concurrency = int(getattr(self.settings, "claude_plan_concurrency", 1) or 1)
        with _slot(concurrency):
            data = retry_call(once, sleep=self._sleep,
                              label=f"Claude plan call to {claude_plan.anthropic_model(agent.model)}")
        return LLMResponse(message=parse_reply(data, names), usage=_usage(data), model=agent.model)

    def _turn(self, cmd: list[str], stdin: str, workdir: Path) -> dict[str, Any]:
        try:
            proc = self._run(cmd, input=stdin, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=self.timeout_s,
                             cwd=str(workdir), env=claude_plan.cli_env(), check=False,
                             creationflags=claude_plan._no_window())
        except subprocess.TimeoutExpired:
            raise LLMTimeoutError(f"Claude plan call exceeded {self.timeout_s:g}s") from None
        try:
            data = json.loads(proc.stdout or "")
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        check_errors(data, returncode=proc.returncode, stderr=proc.stderr or "")
        return data
