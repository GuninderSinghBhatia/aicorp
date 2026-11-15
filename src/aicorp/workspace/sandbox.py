"""Command sandbox. Part C 2.11. FROZEN CONTRACT (V3 Phase 0): Sandbox, SandboxManager
interface, SubprocessSandbox. V3 stream S4 implements DockerSandbox and the docker branch
of SandboxManager.

Every agent and tester command goes through a Sandbox:
- SubprocessSandbox: the V1 runner (allowlisted env, kill-aware, output cap). Dev fallback;
  NOT a security boundary.
- DockerSandbox (S4): one container per run, --network none, CPU/memory limits, only the
  run's workspace mounted read-write at /workspace (plus explicitly requested read-only
  mounts, e.g. the tester's hidden tests). Killing the run kills the container, which also
  ends background processes.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from aicorp.config import Settings
from aicorp.tools.shell import ShellResult, run_command


class Sandbox(Protocol):
    kind: str  # "subprocess" | "docker"

    def run(
        self,
        cmd: str,
        *,
        timeout_s: float,
        output_cap: int,
        should_stop: Callable[[], bool] | None = None,
        ro_mounts: dict[str, Path] | None = None,
        cwd: str = "",
    ) -> ShellResult:
        """Run `cmd` inside the run's workspace (cwd = workspace-relative subdir, "" = root).
        ro_mounts: name -> host directory made available READ-ONLY to this command at
        self.mount_path(name). Output is redacted and capped; timeout / should_stop kill the
        command (exit_code -1)."""
        ...

    def mount_path(self, name: str) -> str:
        """Where a ro_mount named `name` appears to the command (host path for subprocess,
        /mnt/<name> for docker)."""
        ...

    def close(self) -> None:
        """Stop everything this sandbox started (docker: remove the container)."""
        ...


class SubprocessSandbox:
    kind = "subprocess"

    def __init__(self, workspace_root: Path) -> None:
        self.root = Path(workspace_root)
        self._mounts: dict[str, Path] = {}

    def run(self, cmd: str, *, timeout_s: float, output_cap: int,
            should_stop: Callable[[], bool] | None = None,
            ro_mounts: dict[str, Path] | None = None, cwd: str = "") -> ShellResult:
        self._mounts.update(ro_mounts or {})
        where = self.root / cwd if cwd else self.root
        return run_command(cmd, where, timeout_s, output_cap, should_stop=should_stop)

    def mount_path(self, name: str) -> str:
        return str(self._mounts[name])

    def close(self) -> None:
        return None


class SandboxManager:
    """One sandbox per run. settings.sandbox picks the kind ("auto" -> docker when the
    daemon answers, else subprocess)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        self._by_run: dict[str, Sandbox] = {}

    def kind(self) -> str:
        """The resolved kind for new sandboxes: "subprocess" or "docker"."""
        mode = self.settings.sandbox
        if mode == "subprocess":
            return "subprocess"
        if mode == "docker":
            return "docker"
        return "docker" if docker_available() else "subprocess"

    def for_run(self, run_id: str, workspace_root: Path) -> Sandbox:
        with self._lock:
            sb = self._by_run.get(run_id)
            if sb is None:
                if self.kind() == "docker":
                    sb = self._docker(run_id, workspace_root)
                else:
                    sb = SubprocessSandbox(workspace_root)
                self._by_run[run_id] = sb
            return sb

    def _docker(self, run_id: str, workspace_root: Path) -> Sandbox:
        raise NotImplementedError("V3 S4 Sandbox: DockerSandbox")

    def close(self, run_id: str) -> None:
        with self._lock:
            sb = self._by_run.pop(run_id, None)
        if sb is not None:
            sb.close()


def sandbox_for(services: object, run_id: str) -> Sandbox:
    """The run's sandbox (services.sandboxes), or a SubprocessSandbox when services has no
    manager (unit tests)."""
    ws = services.workspaces.get(run_id)  # type: ignore[attr-defined]
    mgr = getattr(services, "sandboxes", None)
    return mgr.for_run(run_id, ws.root) if mgr is not None else SubprocessSandbox(ws.root)


def docker_available() -> bool:
    """True when `docker info` answers within a few seconds. S4 implements."""
    return False
