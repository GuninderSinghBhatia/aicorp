"""Subprocess shell for agents (run_shell tool). Part C 2.11.

NOT A SECURITY BOUNDARY. V1 runs commands with subprocess in the run's workspace with a
timeout and an output cap, and nothing else: commands can read and write anywhere the
aicorp process can, and can reach the network. The sandbox (Docker container per run, no
network, CPU/memory limits) arrives in V3; hardening in V5.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from aicorp.tools.base import ToolContext, ToolSpec

_IS_WINDOWS = os.name == "nt"


@dataclass(frozen=True)
class ShellResult:
    exit_code: int  # -1 when the command was killed on timeout
    output: str  # stdout + stderr, capped from the tail
    timed_out: bool


def shell_env() -> dict[str, str]:
    """Environment for agent commands: no .pyc files, and `python` resolves to the
    interpreter running aicorp (its venv has pytest)."""
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    exe_dir = str(Path(sys.executable).parent)
    env["PATH"] = exe_dir + os.pathsep + env.get("PATH", "")
    return env


def cap_tail(text: str, cap: int) -> str:
    """Keep the last `cap` chars (the end of test output is where the summary lives)."""
    if len(text) <= cap:
        return text
    return f"[... truncated {len(text) - cap} chars ...]\n" + text[-cap:]


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    if _IS_WINDOWS:
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def run_command(cmd: str, cwd: Path, timeout_s: float, output_cap: int) -> ShellResult:
    """Run `cmd` through the system shell in `cwd`. On timeout the whole process tree is
    killed (Windows: taskkill /T /F; POSIX: the process group). Not a security boundary."""
    kwargs: dict[str, object] = {}
    if _IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(  # noqa: S602 - shell=True by design, see module docstring
        cmd,
        shell=True,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=shell_env(),
        **kwargs,  # type: ignore[arg-type]
    )
    timed_out = False
    try:
        out, _ = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            out, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out = b""
    text = (out or b"").decode("utf-8", errors="replace").replace("\r\n", "\n")
    if timed_out:
        text += f"\n[killed: timed out after {timeout_s}s]"
        return ShellResult(exit_code=-1, output=cap_tail(text, output_cap), timed_out=True)
    return ShellResult(exit_code=proc.returncode, output=cap_tail(text, output_cap), timed_out=False)


def format_result(result: ShellResult) -> str:
    head = f"exit_code={result.exit_code}" + (" (timed out)" if result.timed_out else "")
    return f"{head}\n{result.output}"


# ---- run_shell tool -----------------------------------------------------------------


class RunShellArgs(BaseModel):
    cmd: str = Field(description="Shell command to run in the workspace root.")
    timeout: int = Field(default=60, ge=1, description="Seconds before the command is killed.")


def _run_shell(ctx: ToolContext, args: RunShellArgs) -> str:
    settings = ctx.services.settings
    ws = ctx.services.workspaces.get(ctx.run_id)
    timeout = min(args.timeout, settings.shell_timeout_s)
    result = run_command(args.cmd, ws.root, timeout, settings.shell_output_cap_chars)
    return format_result(result)


RUN_SHELL = ToolSpec(
    name="run_shell",
    description=(
        "Run a shell command in the workspace root (no network expected). Returns the exit "
        "code and the output tail. `python` is the project interpreter with pytest."
    ),
    args_model=RunShellArgs,
    handler=_run_shell,
)
