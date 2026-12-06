"""Builders as real Codex sessions (docs/llm-router.md, "Builders").

The OpenAI twin of runtime/claude_code_builder.py: a builder seat on a "chatgpt:" model
(the owner's ChatGPT plan, through their own `codex login`) runs each turn as one
`codex exec --json` session IN the project folder, resumed on the agent's next turn
(`codex exec resume <thread id>`). The prompt, the STATUS / HANDOFF protocol and the
reporting are shared with the Claude Code builder.

Fences:
- `--sandbox workspace-write -a never`: Codex writes only inside the project folder (.git
  stays read-only to it) and never asks; network is on so installs work. There is no
  per-command allowlist like Claude Code's: an allowed install runs package scripts.
- `--ignore-user-config --ignore-rules`: the owner's Codex config, MCP servers and rules do
  not apply to agent turns.
- One turn at a time (the Codex slot), a wall-clock timeout, the kill switch checked
  before it starts, and a budget reservation settled at the turn's real usage.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aicorp import codex_cli
from aicorp.errors import Halted
from aicorp.models.budget import Usage
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec
from aicorp.runtime import claude_code_builder as ccb
from aicorp.runtime.claude_plan_llm import (
    ClaudePlanFailed,
    ClaudePlanNotSignedIn,
    ClaudePlanTransient,
    ClaudePlanUsageLimit,
)

if TYPE_CHECKING:
    from aicorp.services import Services

PLAN_PREFIX = "chatgpt:"
API_PREFIX = "openai:"
FENCE: tuple[str, ...] = (
    "--sandbox", "workspace-write", "-a", "never", "--skip-git-repo-check",
    "--ignore-user-config", "--ignore-rules",
    "-c", "sandbox_workspace_write.network_access=true",
)

_LOGIN_RE = re.compile(r"401|unauthori[sz]ed|not logged in|codex login|invalid api key",
                       re.IGNORECASE)
_LIMIT_RE = re.compile(r"usage limit|rate.?limit|429|too many requests|quota", re.IGNORECASE)
_TRANSIENT_RE = re.compile(r"overloaded|internal server error|\b5\d\d\b|stream disconnected",
                           re.IGNORECASE)
_NO_SESSION_RE = re.compile(r"session .*not found|no (rollout|session|thread|conversation)"
                            r"( file)? found", re.IGNORECASE)

Runner = Callable[..., Any]

_slots_lock = threading.Lock()
_slots: dict[int, threading.BoundedSemaphore] = {}


class CodexNotSignedIn(ClaudePlanNotSignedIn):
    """Codex is not installed or not signed in (handled like the Claude plan's)."""


def _slot(n: int) -> threading.BoundedSemaphore:
    """Codex's own one-at-a-time slot (separate from the Claude plan's)."""
    with _slots_lock:
        return _slots.setdefault(n, threading.BoundedSemaphore(max(1, n)))


def openai_model(model: str) -> str:
    """"chatgpt:gpt-x" / "openai:gpt-x" -> "gpt-x"."""
    return model.split(":", 1)[1] if ":" in model else model


def applies(services: "Services", agent: AgentSpec, model: str) -> bool:
    """Does this agent's turn run as a Codex session?"""
    s = services.settings
    if not ccb.engine_on(s) or agent.role.strip().lower() not in {
            r.lower() for r in s.claude_code_roles}:
        return False
    if model.startswith(PLAN_PREFIX):
        return True
    # An OpenAI API-key seat uses Codex only when it is installed and a key is saved;
    # otherwise it keeps AI Corp's classic tool loop.
    return (model.startswith(API_PREFIX) and bool(codex_cli.cli_path())
            and api_key_for(services, model) is not None)


def api_key_for(services: "Services", model: str) -> str | None:
    """The owner's OpenAI key for an "openai:" seat (None for a ChatGPT plan seat)."""
    if not model.startswith(API_PREFIX):
        return None
    from aicorp import openai_credentials

    key, _ = openai_credentials.resolve_api_key(services.settings.home)
    return key or None


def run_builder_turn(services: "Services", run_id: str, agent: AgentSpec, inbox: Sequence[Memo],
                     model: str, *, runner: Runner | None = None) -> tuple[int, str]:
    """One builder turn as a Codex session. Returns (steps, outcome) like the classic turn
    loop; raises Halted / TurnAborted from the gate or the budget, and the plan errors."""
    from aicorp.observability import tracing
    from aicorp.runtime import factory
    from aicorp.runtime.llm import _reserve

    s = services.settings
    if services.killswitch.is_engaged(run_id):
        raise Halted("killswitch")
    root = Path(factory.workspace_for(services, run_id, agent.id).root)
    session_file = _session_file(s, run_id, agent.id)
    session_id = ccb._load_session(session_file)
    new_session = session_id is None
    prompt = ccb.build_prompt(services, run_id, agent, inbox, first=new_session)

    remaining = services.ledger.agent_remaining(agent) - services.ledger.agent_reserved(agent.id)
    reserve_usd = max(0.01, min(float(s.claude_code_turn_reserve_usd), remaining))
    reservation = _reserve(services, agent, reserve_usd)
    try:
        with tracing.span("codex_turn", run_id=run_id, agent_id=agent.id, model=model):
            with _slot(int(getattr(s, "claude_plan_concurrency", 1) or 1)):
                parsed, session_id = _run(services, model, root, prompt, session_id,
                                          runner=runner)
            check_errors(parsed)
    except Exception as exc:
        services.store.events.emit(run_id, EventType.LLM_CALL, agent.id, payload={
            "model": model, "agent_name": agent.name, "kind": "codex",
            "error": type(exc).__name__, "reserved_usd": reservation.usd})
        services.ledger.release(reservation)
        raise
    ccb._save_session(session_file, session_id)

    usage = turn_usage(parsed)
    cost = (reservation.usd if usage.tokens_in == 0 and usage.tokens_out == 0
            else services.ledger.cost_of(model, usage))
    result = str(parsed.get("result") or "").strip()
    status, why = ccb.parse_status(result)
    steps = max(1, int(parsed.get("steps") or 0))
    try:
        services.store.events.emit(run_id, EventType.LLM_CALL, agent.id, payload={
            "model": model, "agent_name": agent.name, "kind": "codex",
            "tool_calls": [], "text": ccb._preview(result), "reserved_usd": reservation.usd,
            "steps": steps}, tokens_in=usage.tokens_in, tokens_out=usage.tokens_out,
            cost_usd=cost)
        services.store.events.emit(run_id, EventType.BUILDER_SESSION, agent.id, payload={
            "agent_name": agent.name, "model": model, "engine": "codex", "status": status,
            "why": why[:300], "steps": steps, "new_session": new_session,
            "result": ccb._preview(result, 1500)})
    finally:
        services.ledger.settle(reservation, model, usage)
        services.ledger.release(reservation)
    tracing.after_llm_call(services, agent, model=model, tokens_in=usage.tokens_in,
                           tokens_out=usage.tokens_out, cost_usd=cost)
    ccb._report(services, run_id, agent, status, why, result)
    return steps, f"codex: {status.lower()}"


# ---------------------------------------------------------------- running codex


def command(services: "Services", model: str, root: Path, session_id: str | None) -> list[str]:
    cli = codex_cli.cli_path()
    if not cli:
        raise CodexNotSignedIn(
            f"Codex (`codex`) is not installed on this computer: install it from "
            f"{codex_cli.INSTALL_URL}, run `{codex_cli.LOGIN_COMMAND}`, then try again")
    cmd = [cli, "exec", "--json", *FENCE, "-m", openai_model(model), "-C", str(root),
           "-c", "developer_instructions=" + json.dumps(ccb.RULES)]
    if session_id:
        cmd += ["resume", session_id]
    return [*cmd, "-"]


def env_for(services: "Services", model: str) -> dict[str, str]:
    """The child environment: no API keys for a plan seat; CODEX_API_KEY for an API seat."""
    return codex_cli.cli_env(api_key_for(services, model))


def _run(services: "Services", model: str, root: Path, prompt: str, session_id: str | None,
         *, runner: Runner | None) -> tuple[dict[str, Any], str]:
    """Run the session; a resume of a lost session starts a fresh one once."""
    parsed = _once(services, model, command(services, model, root, session_id), prompt, root,
                   runner)
    if session_id and parsed.get("error") and _NO_SESSION_RE.search(str(parsed["error"])):
        session_id = None
        parsed = _once(services, model, command(services, model, root, None), prompt, root,
                       runner)
    return parsed, str(parsed.get("thread_id") or session_id or "")


def _once(services: "Services", model: str, cmd: list[str], prompt: str, root: Path,
          runner: Runner | None) -> dict[str, Any]:
    from aicorp.runtime.llm import LLMTimeoutError

    run = runner or subprocess.run
    timeout = float(services.settings.claude_code_turn_timeout_s)
    try:
        proc = run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                   errors="replace", timeout=timeout, cwd=str(root),
                   env=env_for(services, model), check=False,
                   creationflags=codex_cli._no_window())
    except subprocess.TimeoutExpired:
        raise LLMTimeoutError(f"Codex builder turn exceeded {timeout:g}s") from None
    parsed = parse_events(proc.stdout or "")
    if proc.returncode != 0 and not parsed.get("error"):
        parsed["error"] = (proc.stderr or "").strip()[-500:] or f"exit code {proc.returncode}"
    if proc.returncode != 0:
        parsed["failed"] = True
    return parsed


# ---------------------------------------------------------------- results


def parse_events(stdout: str) -> dict[str, Any]:
    """Fold a `codex exec --json` stream into {thread_id, result, usage, error, steps}.
    Non-JSON lines are ignored."""
    out: dict[str, Any] = {"thread_id": "", "result": "", "usage": {}, "error": "",
                           "steps": 0, "failed": False}
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("type")
        if kind == "thread.started":
            out["thread_id"] = str(ev.get("thread_id") or "")
        elif kind == "item.completed":
            out["steps"] += 1
            item = ev.get("item") or {}
            if item.get("type") == "agent_message":
                out["result"] = str(item.get("text") or "")
        elif kind == "turn.completed":
            out["usage"] = ev.get("usage") or {}
        elif kind == "turn.failed":
            out["error"] = str((ev.get("error") or {}).get("message") or "turn failed")
            out["failed"] = True
        elif kind == "error":
            out["error"] = str(ev.get("message") or "error")
    return out


def check_errors(parsed: dict[str, Any]) -> None:
    """Raise the right exception for a failed Codex turn (nothing when it succeeded)."""
    if not parsed.get("failed") and parsed.get("result"):
        return
    if not parsed.get("failed") and not parsed.get("error"):
        raise ClaudePlanFailed("Codex finished without a final message")
    said = str(parsed.get("error") or "")
    if _LOGIN_RE.search(said):
        raise CodexNotSignedIn(
            f"Codex is not signed in on this computer: run `{codex_cli.LOGIN_COMMAND}` in a "
            "terminal, then try again")
    if _LIMIT_RE.search(said):
        raise ClaudePlanUsageLimit(
            "your ChatGPT plan's Codex usage limit is reached: wait for it to reset, or move "
            "these seats to other models")
    if _TRANSIENT_RE.search(said):
        raise ClaudePlanTransient("Codex reported a server problem")
    raise ClaudePlanFailed(f"Codex failed: {said[:300] or 'no output'}")


def turn_usage(parsed: dict[str, Any]) -> Usage:
    """Codex counts cached tokens inside input_tokens; cache reads are priced at 0.1x like
    claude_code_builder.turn_usage."""
    u = parsed.get("usage") or {}

    def n(key: str) -> int:
        try:
            return int(u.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    cached = n("cached_input_tokens")
    return Usage(tokens_in=max(0, n("input_tokens") - cached) + round(0.1 * cached),
                 tokens_out=n("output_tokens"))


def _session_file(settings: Any, run_id: str, agent_id: str) -> Path:
    return Path(settings.home) / "codex" / run_id / f"{agent_id}.json"
