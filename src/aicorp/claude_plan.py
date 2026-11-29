"""Claude plan (personal use): agents run on the owner's own Claude subscription through the
unmodified Claude Code CLI (`claude`) installed on this computer.

NOT APPROVED BY ANTHROPIC. Anthropic's Agent SDK terms say third-party developers may not
offer claude.ai login or plan rate limits in their products unless Anthropic has approved it.
The owner chose to use this for themselves, on their own machine, at their own risk (their
Claude account could be restricted). It is opt-in (a seat runs on it only when the owner picks
a "claude-plan:" model) and it must never be offered to anyone else. See
docs/claude-connect-plan.md, Path B.

How it stays inside those limits as far as this code can:
- AI Corp never signs in itself and never reads, stores or forwards a token. The owner runs
  `claude auth login` in a terminal; AI Corp only asks `claude auth status --json`.
- Runs that use plan models are refused unless the server is bound to loopback, and calls go
  one at a time (settings.claude_plan_concurrency, default 1).
- Claude Code's own tools, MCP servers, settings, hooks, CLAUDE.md and session history are
  all off for agent turns: every action an agent takes still goes through AI Corp's gate.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from typing import Any

PREFIX = "claude-plan:"
# Models the owner can pick per seat (Claude Code accepts full model names).
PLAN_MODELS = ("claude-plan:claude-opus-5-5", "claude-plan:claude-sonnet-5-5",
               "claude-plan:claude-haiku-5-5")
PLAN_LABELS = {
    "claude-plan:claude-opus-5-5": "Claude plan · Opus 5.5",
    "claude-plan:claude-sonnet-5-5": "Claude plan · Sonnet 5.5",
    "claude-plan:claude-haiku-5-5": "Claude plan · Haiku 5.5",
}
LOGIN_COMMAND = "claude auth login"
INSTALL_URL = "https://code.claude.com/docs/en/setup"
STATUS_TTL_S = 15.0  # how long one `claude auth status` answer is reused
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})

# Environment variables never handed to `claude`: a key or token there would bill the API
# instead of the plan, and the nesting markers make the CLI think it runs inside a session.
_STRIP_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDECODE",
              "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")

_cache: dict[str, Any] = {"at": 0.0, "value": None}
_cache_lock = threading.Lock()


class ClaudePlanError(Exception):
    """A Claude plan problem, with a message fit to show the owner."""


def is_plan_model(model: str) -> bool:
    return model.startswith(PREFIX)


def anthropic_model(model: str) -> str:
    """"claude-plan:claude-opus-5-5" -> "claude-opus-5-5"."""
    return model[len(PREFIX):] if is_plan_model(model) else model


def cli_path() -> str | None:
    return shutil.which("claude")


def cli_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}


def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _read_status(path: str) -> dict[str, Any]:
    try:
        proc = subprocess.run([path, "auth", "status", "--json"], env=cli_env(),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=20, check=False,
                              creationflags=_no_window())
        data = json.loads(proc.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"installed": True, "signed_in": False, "method": "", "plan": "",
                "error": "could not read `claude auth status`"}
    if not isinstance(data, dict):
        data = {}
    # Only what the panel needs: never the email, organisation or any id.
    return {"installed": True, "signed_in": bool(data.get("loggedIn")),
            "method": str(data.get("authMethod") or ""),
            "plan": str(data.get("subscriptionType") or "")}


def status(*, refresh: bool = False) -> dict[str, Any]:
    """{installed, signed_in, method, plan, login_command}; cached for STATUS_TTL_S."""
    now = time.monotonic()
    with _cache_lock:
        if not refresh and _cache["value"] is not None and now - _cache["at"] < STATUS_TTL_S:
            return dict(_cache["value"])
    path = cli_path()
    value = ({"installed": False, "signed_in": False, "method": "", "plan": ""}
             if not path else _read_status(path))
    value["login_command"] = LOGIN_COMMAND
    value["install_url"] = INSTALL_URL
    with _cache_lock:
        _cache.update(at=time.monotonic(), value=value)
    return dict(value)


def forget_status() -> None:
    with _cache_lock:
        _cache.update(at=0.0, value=None)


def uses_plan(settings: Any) -> bool:
    return any(is_plan_model(m) for m in settings.role_models.values())


def require_local(settings: Any, bind_host: str) -> None:
    """Plan seats run only on a server bound to this computer (personal use)."""
    if uses_plan(settings) and (bind_host or "").strip("[]").lower() not in LOOPBACK:
        raise ClaudePlanError(
            "seats on your Claude plan are for your own use on this computer: start the "
            "server on 127.0.0.1 (the default), or pick Console / API models for those seats")
