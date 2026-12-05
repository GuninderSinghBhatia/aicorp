"""Subprocess shell for agents (run_shell tool). Part C 2.11, 2.15.

NOT A SECURITY BOUNDARY. V1 runs commands with subprocess in the run's workspace with a
timeout, an output cap and an allowlisted environment (no API keys, no AICORP_* settings),
and nothing else: commands can read and write anywhere the aicorp process can, and can
reach the network (the owner chose no container isolation; workspace/sandbox.py). Output is redacted (aicorp.redact) before it is returned.
"""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from aicorp.runtime import factory as _factory
from aicorp.desktop import is_desktop
from aicorp.models.run import Artifact
from aicorp.redact import redact, secret_env_names
from aicorp.tools.base import ToolContext, ToolSpec

_IS_WINDOWS = os.name == "nt"
_POLL_S = 0.5

# Variables agent commands may inherit. Everything else (API keys, AICORP_* settings, ...)
# is dropped. HOME / TMPDIR are the POSIX equivalents of USERPROFILE / TEMP.
ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "HOMEDRIVE",
    "HOMEPATH", "USERPROFILE", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
    "LANG", "HOME", "TMPDIR",
)


@dataclass(frozen=True)
class ShellResult:
    exit_code: int  # -1 when the command was killed (timeout or kill switch)
    output: str  # stdout + stderr, capped from the tail, redacted
    timed_out: bool
    killed: bool = False  # stopped because should_stop() returned True (kill switch)


def shell_env(environ: dict[str, str] | None = None) -> dict[str, str]:
    """Allowlisted environment for agent commands (Part C 2.15 V1 hygiene): only the
    names in ENV_ALLOWLIST, never a secret-looking name or AICORP_*; no .pyc files, and
    `python` resolves to the interpreter running aicorp (its venv has pytest)."""
    src = dict(os.environ if environ is None else environ)
    secret = secret_env_names(src)
    allowed = {n.upper() for n in ENV_ALLOWLIST}
    env = {
        k: v
        for k, v in src.items()
        if k.upper() in allowed and k not in secret and not k.upper().startswith("AICORP_")
    }
    path_key = next((k for k in env if k.upper() == "PATH"), "PATH")
    exe_dir = str(Path(sys.executable).parent)
    env[path_key] = exe_dir + os.pathsep + env.get(path_key, "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if is_desktop(src):
        # Agents must not pip-install into the bundled Python: pip refuses outside a venv.
        env["PIP_REQUIRE_VIRTUALENV"] = "1"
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


def run_command(
    cmd: str,
    cwd: Path,
    timeout_s: float,
    output_cap: int,
    *,
    should_stop: Callable[[], bool] | None = None,
) -> ShellResult:
    """Run `cmd` through the system shell in `cwd` with the allowlisted shell_env().
    On timeout, or as soon as `should_stop()` returns True (polled every ~0.5s), the whole
    process tree is killed (Windows: taskkill /T /F; POSIX: the process group) and
    exit_code is -1. The returned output is redacted. Not a security boundary."""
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
    chunks: list[bytes] = []
    stdout = proc.stdout
    assert stdout is not None

    def _drain() -> None:  # read concurrently so a chatty command cannot fill the pipe
        try:
            for chunk in iter(lambda: stdout.read1(65536), b""):
                chunks.append(chunk)
        except (OSError, ValueError):
            pass

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout_s
    timed_out = killed = False
    while True:
        remaining = deadline - time.monotonic()
        try:
            proc.wait(timeout=max(min(_POLL_S, remaining), 0.01))
            break
        except subprocess.TimeoutExpired:
            pass
        if should_stop is not None:
            try:
                killed = bool(should_stop())
            except Exception:  # noqa: BLE001 - a broken probe must not leave the process running
                killed = False
            if killed:
                break
        if time.monotonic() >= deadline:
            timed_out = True
            break
    if timed_out or killed:
        _kill_tree(proc)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
    reader.join(timeout=10)
    try:
        stdout.close()
    except OSError:
        pass
    text = b"".join(chunks).decode("utf-8", errors="replace").replace("\r\n", "\n")
    if killed:
        text += "\n[killed by kill switch]"
    elif timed_out:
        text += f"\n[killed: timed out after {timeout_s}s]"
    output = redact(cap_tail(text, output_cap))
    if timed_out or killed:
        return ShellResult(exit_code=-1, output=output, timed_out=timed_out, killed=killed)
    return ShellResult(exit_code=proc.returncode, output=output, timed_out=False)


def format_result(result: ShellResult) -> str:
    if result.timed_out:
        note = " (timed out)"
    elif result.killed:
        note = " (killed by kill switch)"
    else:
        note = ""
    return f"exit_code={result.exit_code}{note}\n{result.output}"


# ---- helpers shared with run_tests: kill probe and changed-file artifacts -------------


def kill_probe(ctx: ToolContext) -> Callable[[], bool]:
    """should_stop for run_command: True once the run's kill switch is engaged."""
    return lambda: ctx.services.killswitch.is_engaged(ctx.run_id)


def snapshot_files(root: Path, files: list[str]) -> dict[str, str]:
    """Workspace-relative path -> sha256 of the file's bytes (unreadable files skipped)."""
    base = root.resolve()
    out: dict[str, str] = {}
    for rel in files:
        try:
            out[rel] = hashlib.sha256((base / rel).read_bytes()).hexdigest()
        except OSError:
            continue
    return out


def record_changes(ctx: ToolContext, before: dict[str, str], after: dict[str, str]) -> str:
    """Record an Artifact (the store emits artifact.written; author = the calling agent)
    for every file a command created or changed. Returns a note for the tool output, which
    also names deleted files so the tool.call event records them."""
    changed = sorted(p for p, sha in after.items() if before.get(p) != sha)
    deleted = sorted(p for p in before if p not in after)
    for path in changed:
        ctx.services.store.record_artifact(
            Artifact(run_id=ctx.run_id, path=path, sha256=after[path], author_id=ctx.agent.id)
        )
    lines: list[str] = []
    if changed:
        lines.append("files written: " + ", ".join(changed))
    if deleted:
        lines.append("files deleted: " + ", ".join(deleted))
    return "\n" + "\n".join(lines) if lines else ""


# ---- run_shell tool -----------------------------------------------------------------


class RunShellArgs(BaseModel):
    cmd: str = Field(description="Shell command to run in the workspace root.")
    timeout: int = Field(default=60, ge=1, description="Seconds before the command is killed.")


def _run_shell(ctx: ToolContext, args: RunShellArgs) -> str:
    settings = ctx.services.settings
    ws = _factory.workspace_for(ctx.services, ctx.run_id, ctx.agent.id)
    timeout = min(args.timeout, settings.shell_timeout_s)
    before = snapshot_files(ws.root, ws.list_files())
    from aicorp.workspace.sandbox import sandbox_for  # V3: every command runs in the run's sandbox

    result = sandbox_for(ctx.services, ctx.run_id, ctx.agent.id).run(
        args.cmd, timeout_s=timeout, output_cap=settings.shell_output_cap_chars,
        should_stop=kill_probe(ctx),
    )
    # Projects on the owner's PC: deleting a committed file needs the owner's OK.
    held = ws.hold_deletes(ctx.agent.name)
    note = record_changes(ctx, before, snapshot_files(ws.root, ws.list_files()))
    if held:
        note += ("\nnot deleted (the owner approves deletes in this project; the files were "
                 "put back and the owner was asked): " + ", ".join(held[:50])
                 + "\nDo not delete them again; work as if they stay until the owner decides.")
    return redact(format_result(result) + note)


RUN_SHELL = ToolSpec(
    name="run_shell",
    description=(
        "Run a shell command in the workspace root (no network expected). Returns the exit "
        "code and the output tail. `python` is the project interpreter with pytest."
    ),
    args_model=RunShellArgs,
    handler=_run_shell,
)
