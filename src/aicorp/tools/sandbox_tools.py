"""Sandbox tools (V7 S1, docs/sandbox-and-github.md). FROZEN names and arguments (Phase 0);
stream S1 implements the handlers.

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

from aicorp.errors import ToolDenied
from aicorp.tools.base import ToolContext, ToolSpec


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


def _todo(ctx: ToolContext, args: BaseModel) -> str:  # replaced by S1
    raise ToolDenied("the sandbox tools are not available yet")


SANDBOX_CREATE = ToolSpec(
    "sandbox_create", "Start your own isolated sandbox (CPU, memory, time and disk limited, no "
    "network unless allowlisted, no secrets).", SandboxCreateArgs, _todo)
SANDBOX_EXEC = ToolSpec(
    "sandbox_exec", "Run a command in your sandbox. Returns the exit code, stdout and stderr.",
    SandboxExecArgs, _todo)
SANDBOX_READ = ToolSpec(
    "sandbox_read", "Read a file inside your sandbox.", SandboxReadArgs, _todo)
SANDBOX_WRITE = ToolSpec(
    "sandbox_write", "Write a file inside your sandbox.", SandboxWriteArgs, _todo)
SANDBOX_DESTROY = ToolSpec(
    "sandbox_destroy", "Tear down your sandbox.", SandboxDestroyArgs, _todo)
