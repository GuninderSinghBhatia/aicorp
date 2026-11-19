"""Sandbox tools (V7 S1, docs/sandbox-and-github.md). FROZEN names and arguments (Phase 0);
S1 implements the handlers below.

sandbox_create(agent_id, limits)      start the caller's sandbox
sandbox_exec(agent_id, command)       run a command: exit code, stdout and stderr
sandbox_read(agent_id, path) / sandbox_write(agent_id, path, content)
sandbox_destroy(agent_id)             tear it down

Rules the handlers enforce:
- `agent_id` empty = the caller. An agent may only touch ITS OWN sandbox; destroying someone
  else's is HR's job (deterministic policy code, see governance/policies.py) and the kill
  switch's, not a tool call.
- Every call goes through the governance gate (the registry already does) and is charged:
  sandbox runtime is billed to the agent like tokens (settings.sandbox_usd_per_second), and
  a command's timeout is capped by what the agent and the company can still afford, so the
  hard budget cap holds.
- No secrets inside: the container environment is the allowlist in workspace/sandbox.py.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from aicorp.errors import AicorpError, ToolDenied
from aicorp.redact import redact
from aicorp.tools.base import ToolContext, ToolSpec
from aicorp.tools.shell import format_result, record_changes, snapshot_files
from aicorp.workspace.sandbox import SandboxManager, sandbox_for, scratch_rel


class SandboxLimits(BaseModel):
    """Per-sandbox limits. Each is capped by the settings ceiling; hitting one kills the run."""

    cpus: float | None = Field(default=None, gt=0, description="CPU cores.")
    memory_mb: int | None = Field(default=None, gt=0, description="Memory in MB.")
    wall_s: int | None = Field(default=None, gt=0, description="Wall-clock seconds per command.")
    disk_mb: int | None = Field(default=None, gt=0, description="Private scratch disk in MB.")


class SandboxCreateArgs(BaseModel):
    agent_id: str = Field(default="", description="Your own id (leave empty).")
    limits: SandboxLimits = Field(default_factory=SandboxLimits)


class SandboxExecArgs(BaseModel):
    agent_id: str = Field(default="", description="Your own id (leave empty).")
    command: str = Field(description="Shell command to run in the sandbox.")
    timeout: int = Field(default=60, ge=1, description="Seconds before the command is killed.")


class SandboxReadArgs(BaseModel):
    agent_id: str = Field(default="", description="Your own id (leave empty).")
    path: str = Field(description="Path inside the sandbox (workspace-relative or /scratch/...).")


class SandboxWriteArgs(BaseModel):
    agent_id: str = Field(default="", description="Your own id (leave empty).")
    path: str = Field(description="Path inside the sandbox (workspace-relative or /scratch/...).")
    content: str


class SandboxDestroyArgs(BaseModel):
    agent_id: str = Field(default="", description="Your own id (leave empty).")


_MAX_FILE_CHARS = 20_000


def _owner(ctx: ToolContext, agent_id: str) -> str:
    """The caller's own id. A caller may only touch its own sandbox: destroying someone
    else's is HR's and the kill switch's job."""
    who = (agent_id or "").strip()
    if who and who not in (ctx.agent.id, ctx.agent.name):
        raise ToolDenied("you can only use your own sandbox")
    return ctx.agent.id


def _manager(ctx: ToolContext) -> SandboxManager | None:
    return getattr(ctx.services, "sandboxes", None)


def _sandbox_create(ctx: ToolContext, args: SandboxCreateArgs) -> str:
    owner = _owner(ctx, args.agent_id)
    mgr = _manager(ctx)
    if mgr is None:
        raise ToolDenied("sandboxes are not available in this run")
    root = ctx.services.workspaces.get(ctx.run_id).root
    requested = args.limits.model_dump(exclude_none=True)
    try:
        sb, note = mgr.create(ctx.run_id, root, owner, requested)
    except AicorpError as exc:
        raise ToolDenied(f"sandbox could not start: {exc}") from exc
    lim = mgr.effective_limits(requested)
    return redact(
        f"sandbox {note}: kind={sb.kind}, cpus={lim['cpus']:g}, memory={lim['memory_mb']}MB, "
        f"wall={lim['wall_s']}s per command, scratch={lim['disk_mb']}MB at /scratch, "
        f"network={'allowlist only' if ctx.services.settings.sandbox_network_allow else 'none'}"
        "; no secrets inside")


def _sandbox_exec(ctx: ToolContext, args: SandboxExecArgs) -> str:
    owner = _owner(ctx, args.agent_id)
    settings = ctx.services.settings
    ws = ctx.services.workspaces.get(ctx.run_id)
    timeout = min(args.timeout, settings.sandbox_wall_s)
    from aicorp.tools.shell import kill_probe

    before = snapshot_files(ws.root, ws.list_files())
    result = sandbox_for(ctx.services, ctx.run_id, owner).run(
        args.command, timeout_s=timeout, output_cap=settings.shell_output_cap_chars,
        should_stop=kill_probe(ctx))
    note = record_changes(ctx, before, snapshot_files(ws.root, ws.list_files()))
    text = format_result(result)
    if result.timed_out:
        text += (f"\n[LIMIT HIT: wall-clock limit of {timeout}s; the command was killed. "
                 "Run something shorter or in the background.]")
    return redact(text + note)


def _target(ctx: ToolContext, owner: str, path: str) -> tuple[str, str]:
    """("scratch", rel) for /scratch/..., else ("workspace", workspace-relative path)."""
    if not isinstance(path, str) or not path.strip():
        raise ToolDenied("path must not be empty")
    rel = scratch_rel(path)
    if rel is not None:
        if not rel:
            raise ToolDenied("path is the scratch directory itself")
        return "scratch", rel
    norm = path.replace("\\", "/")
    if norm.startswith("/workspace/"):
        norm = norm[len("/workspace/"):]
    return "workspace", ctx.services.workspaces.get(ctx.run_id).relpath(norm)


def _scratch_sandbox(ctx: ToolContext, owner: str) -> object:
    sb = sandbox_for(ctx.services, ctx.run_id, owner)
    if not hasattr(sb, "read_scratch"):
        raise ToolDenied("this sandbox has no private /scratch (per-agent sandboxes are off)")
    return sb


def _sandbox_read(ctx: ToolContext, args: SandboxReadArgs) -> str:
    owner = _owner(ctx, args.agent_id)
    where, rel = _target(ctx, owner, args.path)
    try:
        if where == "scratch":
            text = _scratch_sandbox(ctx, owner).read_scratch(rel)  # type: ignore[attr-defined]
        else:
            text = ctx.services.workspaces.get(ctx.run_id).read_text(
                rel, max_chars=_MAX_FILE_CHARS)
    except FileNotFoundError as exc:
        raise ToolDenied(str(exc)) from exc
    if len(text) > _MAX_FILE_CHARS:
        text = text[:_MAX_FILE_CHARS] + f"\n[... truncated, {len(text)} chars total]"
    return redact(text)


def _sandbox_write(ctx: ToolContext, args: SandboxWriteArgs) -> str:
    owner = _owner(ctx, args.agent_id)
    where, rel = _target(ctx, owner, args.path)
    if where == "scratch":
        _scratch_sandbox(ctx, owner).write_scratch(rel, args.content)  # type: ignore[attr-defined]
        return f"wrote /scratch/{rel} ({len(args.content)} chars)"
    ws = ctx.services.workspaces.get(ctx.run_id)
    before = snapshot_files(ws.root, [rel])
    ws.write_text(rel, args.content)
    note = record_changes(ctx, before, snapshot_files(ws.root, [rel]))
    return f"wrote {rel} ({len(args.content)} chars){note}"


def _sandbox_destroy(ctx: ToolContext, args: SandboxDestroyArgs) -> str:
    owner = _owner(ctx, args.agent_id)
    mgr = _manager(ctx)
    if mgr is None:
        raise ToolDenied("sandboxes are not available in this run")
    if mgr.destroy_owner(ctx.run_id, owner, "destroyed by its owner"):
        return "sandbox destroyed (a new one starts on your next sandbox_exec)"
    return "you have no sandbox of your own to destroy"


SANDBOX_CREATE = ToolSpec(
    "sandbox_create", "Start your own isolated sandbox (CPU, memory, time and disk limited, no "
    "network unless allowlisted, no secrets).", SandboxCreateArgs, _sandbox_create)
SANDBOX_EXEC = ToolSpec(
    "sandbox_exec", "Run a command in your sandbox. Returns the exit code, stdout and stderr.",
    SandboxExecArgs, _sandbox_exec)
SANDBOX_READ = ToolSpec(
    "sandbox_read", "Read a file inside your sandbox.", SandboxReadArgs, _sandbox_read)
SANDBOX_WRITE = ToolSpec(
    "sandbox_write", "Write a file inside your sandbox.", SandboxWriteArgs, _sandbox_write)
SANDBOX_DESTROY = ToolSpec(
    "sandbox_destroy", "Tear down your sandbox.", SandboxDestroyArgs, _sandbox_destroy)
