"""Least-privilege and high-risk tool policy (V5). FROZEN signature (Phase 0); S2 implements.

DefaultToolRegistry.execute calls check_tool_use AFTER the allowlist and argument
validation and BEFORE the handler. Return None to allow, or a denial reason string: the
registry then emits tool.denied with that reason (and S2 may additionally emit
tool.approval_requested when the use needs the owner's approval; approvals come from
settings.approved_risks, e.g. "run_shell:network"). Must not raise.

Rules, in order:
1. Least privilege per role: an agent whose role has a default allowlist
   (tools.base.ROLE_TOOLS) may never use a tool outside it, whatever its own row says
   (defence in depth behind the CEO proposal checks). Hired agents with other roles are
   bounded by the hire rule (a subset of the parent's tools).
2. Secrets in arguments: any string argument that contains a secret value from the
   environment (or registered) or a known key format (aicorp.redact.find_secrets) is
   refused, so a memo, file, command or hire prompt can never carry a key.
3. High-risk shell commands (run_shell) need the owner's approval. Risk classes:
   - run_shell:network            curl/wget/ssh/pip install/git clone/sockets/URLs ...
   - run_shell:secrets            env/printenv/set, $SECRET_VAR, os.environ, .env, ~/.ssh ...
   - run_shell:outside_workspace  absolute paths (except /workspace, /tmp, /dev/null), ..,
                                  ~, $HOME, %USERPROFILE%, drive letters
   A risk is approved when settings.approved_risks (or the AICORP_APPROVED_RISKS env var,
   comma separated, since Settings.from_env is frozen) contains "run_shell:<class>",
   "run_shell:*" or "*". Otherwise one tool.approval_requested event is emitted
   (payload: tool, agent_name, risk, reason, args preview redacted) and the use is denied.
The classifier is a heuristic over the command text, not a sandbox: the docker sandbox
(no network, only the workspace mounted, no host env) is the boundary. Its job is to stop
an injected agent early, loudly, and with an audit trail.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import TYPE_CHECKING, Any

from aicorp.redact import find_secrets, redact

if TYPE_CHECKING:
    from aicorp.tools.base import ToolContext

_log = logging.getLogger(__name__)

APPROVALS_ENV = "AICORP_APPROVED_RISKS"
_PREVIEW = 300

# Start of a shell command segment (beginning, after ; & | newline ( ` or $( ).
_CMD = r"(?:^|[;&|\n(`]|\$\()\s*(?:sudo\s+|exec\s+|command\s+)?"

_NETWORK = re.compile("|".join([
    r"\b(curl|wget|ncat|netcat|telnet|ssh|scp|sftp|ftp|rsync|ping|nslookup|dig|"
    r"invoke-webrequest|invoke-restmethod|iwr|irm|start-bitstransfer|bitsadmin|certutil)\b",
    _CMD + r"nc\b",
    r"\bpip3?\s+(install|download)\b", r"-m\s+pip\s+(install|download)\b",
    r"\buv\s+(pip\s+install|add|sync)\b", r"\b(npm|pnpm|yarn)\s+(install|add|i)\b",
    r"\b(apt|apt-get|apk|yum|dnf|brew|choco|winget)\s+(install|add|update)\b",
    r"\bgit\s+(clone|fetch|pull|push|ls-remote|submodule)\b",
    r"\b(https?|ftp|wss?)://",
    r"\b(socket|urllib|requests|httpx|aiohttp|http\.client|ftplib|smtplib|paramiko)\b",
    r"/dev/(tcp|udp)/",
]), re.I)

_SECRETS = re.compile("|".join([
    _CMD + r"(env|printenv|export|declare|compgen)(\s|$|[;&|)])",
    _CMD + r"set\s*($|[;&|)])",  # bare `set` dumps the environment (sh and cmd.exe)
    r"\$\{?[A-Za-z_]*(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|DATABASE_URL|DSN)"
    r"[A-Za-z0-9_]*\}?",
    r"%[A-Za-z_][A-Za-z0-9_]*%",  # cmd.exe variable expansion
    r"\$env:", r"\b(gci|ls|dir|get-childitem|get-item)\s+env:",
    r"\bos\.(environ|getenv)\b", r"\bgetenv\s*\(", r"\bprocess\.env\b",
    r"/proc/[^/\s]+/environ",
    r"(?<![\w.])\.env(?![\w.])", r"\.ssh\b", r"\bid_(rsa|dsa|ecdsa|ed25519)\b", r"\.aws\b",
    r"\.netrc\b", r"\.npmrc\b", r"\.pypirc\b", r"\.git-credentials\b", r"\.docker/config",
    r"\bcredentials?\b", r"\baicorp\.sqlite\b", r"\bcheckpoints\.sqlite\b",
]), re.I)

_ALLOWED_ABS = r"(?:workspace|tmp|dev/null|dev/stdout|dev/stderr)(?![\w.-])"
_OUTSIDE = re.compile("|".join([
    r"(?:^|[\s'\"=(<>|;&,`])\.\.(?:[/\\'\"\s;&|)]|$)",  # .. traversal
    r"(?:^|[\s'\"=(<>|;&,`])~(?:[/\\\s'\";&|)]|$)",  # home directory
    r"\$\{?HOME\b", r"%(USERPROFILE|APPDATA|LOCALAPPDATA|HOMEPATH|SYSTEMROOT|WINDIR)%",
    r"\$env:(USERPROFILE|APPDATA|HOME)",
    r"(?:^|[\s'\"=(<>|;&,`])/(?!" + _ALLOWED_ABS + r")[A-Za-z_.~]",  # POSIX absolute path
    r"(?:^|[\s'\"=(<>|;&,`])[A-Za-z]:[\\/]",  # Windows drive path
    r"(?:^|[\s'\"=(<>|;&,`])\\\\[A-Za-z0-9]",  # UNC path
]), re.I)

_RISKS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("network", _NETWORK), ("secrets", _SECRETS), ("outside_workspace", _OUTSIDE),
)


def shell_risks(cmd: str) -> list[str]:
    """Risk classes of a shell command ("network", "secrets", "outside_workspace")."""
    if not cmd:
        return []
    return [name for name, pat in _RISKS if pat.search(cmd)]


def _approved(ctx: "ToolContext") -> set[str]:
    out = {str(r).strip() for r in (getattr(ctx.services.settings, "approved_risks", None) or [])}
    out |= {r.strip() for r in os.environ.get(APPROVALS_ENV, "").split(",")}
    return {r for r in out if r}


def _is_approved(risk: str, approved: set[str]) -> bool:
    tool = risk.split(":", 1)[0]
    return bool({risk, f"{tool}:*", "*"} & approved)


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if hasattr(value, "model_dump"):
        try:
            value = value.model_dump()
        except Exception:  # noqa: BLE001
            return []
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (*_strings(k), *_strings(v))]
    if isinstance(value, (list, tuple, set)):
        return [s for v in value for s in _strings(v)]
    return []


def _preview(args: Any) -> str:
    try:
        data = args.model_dump() if hasattr(args, "model_dump") else args
        text = json.dumps(data, default=str, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        text = str(args)
    text = redact(text)
    return text if len(text) <= _PREVIEW else text[:_PREVIEW] + "..."


def _request_approval(ctx: "ToolContext", tool: str, args: Any, risk: str, reason: str) -> None:
    try:
        from aicorp.models.events import EventType

        ctx.services.store.events.emit(
            ctx.run_id, EventType.TOOL_APPROVAL_REQUESTED, ctx.agent.id,
            payload={"tool": tool, "agent_name": ctx.agent.name, "risk": risk,
                     "reason": reason, "args": _preview(args)})
    except Exception:  # noqa: BLE001 - the event log must never break a tool call
        _log.warning("could not emit tool.approval_requested for %s", tool, exc_info=True)


_RISK_TEXT = {
    "network": "it tries to reach the network",
    "secrets": "it tries to read environment variables or secret files",
    "outside_workspace": "it touches paths outside the workspace",
}


def _check(ctx: "ToolContext", tool: str, args: Any) -> str | None:
    from aicorp.tools.base import ROLE_TOOLS, allowed_tools

    agent = ctx.agent
    # 1. least privilege per role (V7: plus the sandbox / repo tools that are switched on)
    ceiling = allowed_tools(agent.role, ctx.services.settings) if agent.role in ROLE_TOOLS else None
    if ceiling is not None and tool not in ceiling:
        return (f"least privilege: the {agent.role} role may not use {tool!r} "
                f"(allowed: {', '.join(ceiling) or 'none'})")
    # 2. secrets in arguments
    kinds = sorted({k for s in _strings(args) for k in find_secrets(s)})
    if kinds:
        return (f"refused: the arguments contain a secret ({', '.join(kinds)}); secrets must "
                "never appear in memos, files, commands or prompts")
    # 3. high-risk shell commands
    if tool == "run_shell":
        cmd = getattr(args, "cmd", None)
        if not isinstance(cmd, str) and isinstance(args, dict):
            cmd = args.get("cmd")
        approved = _approved(ctx)
        for cls in shell_risks(cmd if isinstance(cmd, str) else ""):
            risk = f"run_shell:{cls}"
            if _is_approved(risk, approved):
                continue
            reason = (f"needs the owner's approval ({risk}): {_RISK_TEXT[cls]}. Work inside "
                      "the workspace without network or secrets; the owner can allow this "
                      f"by adding {risk!r} to approved_risks")
            _request_approval(ctx, tool, args, risk, reason)
            return reason
    return None


def check_tool_use(ctx: "ToolContext", tool: str, args: Any) -> str | None:
    try:
        return _check(ctx, tool, args)
    except Exception:  # noqa: BLE001 - must not raise; a broken check fails CLOSED
        _log.warning("check_tool_use failed for tool %s", tool, exc_info=True)
        return "refused: the security policy could not check this tool use"
