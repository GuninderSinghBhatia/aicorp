"""Command sandbox. Part C 2.11. FROZEN CONTRACT (V3 Phase 0): Sandbox, SandboxManager
interface, SubprocessSandbox. V3 stream S4 implements DockerSandbox and the docker branch
of SandboxManager.

Every agent and tester command goes through a Sandbox:
- SubprocessSandbox: the V1 runner (allowlisted env, kill-aware, output cap). Dev fallback;
  NOT a security boundary.
- DockerSandbox (S4): one container per run, --network none, CPU/memory limits, only the
  run's workspace mounted read-write at /workspace. A command with explicitly requested
  read-only mounts (e.g. the tester's hidden tests) runs in its own container where the
  workspace is read-only too (see Sandbox.run). Killing the run kills the container, which also
  ends background processes.

DockerSandbox details (S4):
- The run container `aicorp-<run_id>` starts lazily on the first run() as
  `docker run -d ... sleep infinity` with --network none, --cpus/--memory/--pids-limit,
  --read-only (plus a /tmp tmpfs), no-new-privileges, cap-drop ALL, and ONLY the run's
  workspace bind-mounted at /workspace. settings.home, the DBs and the tester dir are never
  mounted (the constructor refuses a workspace that contains any of them).
- Each command is a `docker exec` whose environment is only PYTHONDONTWRITEBYTECODE,
  PYTHONIOENCODING and HOME=/tmp; the host environment never reaches the container.
- Timeout or kill switch: `docker exec` has no reliable way to kill the process tree it
  started, so the whole run container is `docker kill`ed (background processes die with
  it) and recreated lazily by the next run(). The kill switch therefore ends everything.
- ro_mounts: a running container cannot gain mounts, so a command with ro_mounts runs in a
  short-lived `docker run --rm` container with the same limits, the workspace mounted
  READ-ONLY (`-v <ws>:/workspace:ro`) and each mount as `-v <host>:/mnt/<name>:ro`. On
  timeout only that container is killed; on the kill switch the run container is killed
  too.
- Lifecycle changes are logged (logger `aicorp.sandbox`) and, when SandboxManager has a
  store, emitted as events: sandbox.started, sandbox.killed, sandbox.closed (docker), and
  sandbox.started / sandbox.closed with kind "subprocess" for the dev fallback.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from aicorp.config import Settings
from aicorp.errors import AicorpError
from aicorp.redact import redact
from aicorp.tools.shell import ShellResult, cap_tail, run_command

_log = logging.getLogger("aicorp.sandbox")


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
        command (exit_code -1).

        Isolation contract for commands WITH ro_mounts (docker mode; V3 fix): the workspace
        is mounted READ-ONLY (nothing the command runs, e.g. team code imported by a hidden
        test, can create or change files in it, so it cannot copy a ro_mount out), the root
        filesystem is read-only, and /tmp is a writable tmpfs with HOME=/tmp. Callers must
        write scratch files (pytest caches, reports, ini files) under /tmp, not the
        workspace. Commands WITHOUT ro_mounts are unchanged: the workspace is read-write.
        SubprocessSandbox (dev fallback, not a security boundary) does not enforce this."""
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
    daemon answers, else subprocess). "docker" with the daemon down is an error, never a
    silent fallback."""

    def __init__(self, settings: Settings, store: Any = None) -> None:
        self.settings = settings
        self.store = store  # V3: when given, sandbox lifecycle changes become events
        self._lock = threading.Lock()
        self._by_run: dict[str, Sandbox] = {}

    def _emit(self, run_id: str, type_: str, payload: dict[str, Any]) -> None:
        if self.store is None:
            return
        from aicorp.models.events import EventType

        try:
            self.store.events.emit(run_id, EventType(type_), "system", payload=payload)
        except Exception:  # noqa: BLE001 - the event log must never break a command
            _log.warning("could not emit %s for run %s", type_, run_id, exc_info=True)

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
                if self.settings.sandbox == "docker" and not docker_available():
                    raise AicorpError(
                        "AICORP_SANDBOX=docker but the Docker daemon is not answering "
                        "(`docker info` failed). Start Docker and build the image "
                        f"{self.settings.sandbox_image!r} (see docker/README.md), or set "
                        "AICORP_SANDBOX=auto or subprocess.")
                if self.kind() == "docker":
                    sb = self._docker(run_id, workspace_root)
                else:
                    sb = SubprocessSandbox(workspace_root)
                _log.info("sandbox.created run=%s kind=%s", run_id, sb.kind)
                if sb.kind == "subprocess":
                    self._emit(run_id, "sandbox.started",
                               {"kind": "subprocess", "isolated": False,
                                "warning": HOST_SANDBOX_WARNING})
                    _warn_host_sandbox_once()
                self._by_run[run_id] = sb
            return sb

    def _docker(self, run_id: str, workspace_root: Path) -> Sandbox:
        return DockerSandbox(run_id, workspace_root, self.settings,
                             on_event=lambda t, p: self._emit(run_id, t, p))

    # ---- V7: per-agent sandboxes (S1 implements; Phase 0 keeps one sandbox per run) ----

    def for_owner(self, run_id: str, workspace_root: Path, owner: str | None) -> Sandbox:
        """The sandbox of an agent id or "tester". Phase 0: the run's sandbox."""
        return self.for_run(run_id, workspace_root)

    def destroy_owner(self, run_id: str, owner: str, reason: str = "") -> bool:
        """Destroy one owner's sandbox (HR on retire/stale, sandbox_destroy). Emits
        sandbox.destroyed. True when there was one. Phase 0: no-op."""
        return False

    def destroy_all(self, run_id: str, reason: str = "") -> int:
        """Kill switch and run end: stop and destroy every sandbox of the run. Returns how
        many. Phase 0: closes the run's sandbox."""
        self.close(run_id)
        return 1

    def close(self, run_id: str) -> None:
        with self._lock:
            sb = self._by_run.pop(run_id, None)
        if sb is not None:
            sb.close()
            if sb.kind == "subprocess":
                self._emit(run_id, "sandbox.closed", {"kind": "subprocess"})


def sandbox_for(services: object, run_id: str, owner: str | None = None) -> Sandbox:
    """The sandbox for `owner` in this run (services.sandboxes), or a SubprocessSandbox when
    services has no manager (unit tests).

    V7 (docs/sandbox-and-github.md): `owner` is an agent id, or "tester" for the independent
    tester's own sandbox. With settings.sandbox_per_agent off (the default) every owner
    shares the run's sandbox, exactly as before. With it on, each owner gets its own
    container; the project workspace is the only thing they share. S1 implements
    SandboxManager.for_owner."""
    ws = services.workspaces.get(run_id)  # type: ignore[attr-defined]
    mgr = getattr(services, "sandboxes", None)
    if mgr is None:
        return SubprocessSandbox(ws.root)
    return mgr.for_owner(run_id, ws.root, owner)


HOST_SANDBOX_WARNING = (
    "agent code runs on the host (subprocess sandbox, no Docker): it can read your files "
    "and reach the network. Use Docker (AICORP_SANDBOX=docker) for real-model runs.")
_host_warned = False


def _warn_host_sandbox_once() -> None:
    global _host_warned
    if _host_warned:
        return
    _host_warned = True
    _log.warning(HOST_SANDBOX_WARNING)
    try:
        print(f"WARNING: {HOST_SANDBOX_WARNING}", file=sys.stderr)
    except Exception:  # noqa: BLE001 - a closed stderr must not break a run
        pass


def docker_available(timeout_s: float = 5.0) -> bool:
    """True when `docker info` answers with a server version within `timeout_s`; False on
    any error (CLI missing, daemon down, timeout)."""
    try:
        res = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True, text=True, timeout=timeout_s, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0 and bool((res.stdout or "").strip())


# ---- DockerSandbox -------------------------------------------------------------------

_POLL_S = 0.5
_PIDS_LIMIT = "256"
# Matches the `sandbox` user baked into docker/Dockerfile (uid 1000). Never root.
SANDBOX_USER = "1000:1000"
_RUNTIME_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_MOUNT_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# The only environment a container command gets (never the host's).
CONTAINER_ENV: dict[str, str] = {
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONIOENCODING": "utf-8",
    "HOME": "/tmp",  # the root filesystem is read-only; /tmp is a tmpfs
}


def container_name(run_id: str) -> str:
    """`aicorp-<run_id lowercased>`, with characters docker rejects replaced by '-'."""
    return "aicorp-" + re.sub(r"[^a-z0-9_.-]", "-", run_id.lower())


def host_path(path: Path) -> str:
    """A host directory as Docker Desktop expects it in `-v`: on Windows `D:/dir/sub`
    (drive letter kept, forward slashes; the CLI is called without a shell, so no MSYS
    path mangling); elsewhere the absolute POSIX path."""
    p = str(Path(path).resolve())
    return p.replace("\\", "/") if os.name == "nt" else p


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


class DockerSandbox:
    """One container per run (see the module docstring). Commands of one run may run
    concurrently: docker exec handles that; start/kill/close are serialised by a lock."""

    kind = "docker"

    def __init__(self, run_id: str, workspace_root: Path, settings: Settings,
                 on_event: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        self._on_event = on_event or (lambda _t, _p: None)
        self.run_id = run_id
        self.root = Path(workspace_root)
        self.settings = settings
        self.name = container_name(run_id)
        self._lock = threading.Lock()
        self._started = False
        self._closed = False
        self._seq = 0
        self._check_workspace()

    # -- argv builders (pure; unit-tested) --

    def _check_workspace(self) -> None:
        s = self.settings
        for private in (s.home, s.db_path, s.checkpoint_path, s.tester_dir):
            if _is_within(private, self.root):
                raise AicorpError(
                    f"refusing to mount workspace {self.root} into the sandbox: it "
                    f"contains {private}")

    def _limits(self) -> list[str]:
        s = self.settings
        mem = str(s.sandbox_memory)
        args = [
            "--network", "none",
            "--user", SANDBOX_USER,
            "--cpus", str(s.sandbox_cpus),
            "--memory", mem,
            "--memory-swap", mem,  # no swap
            "--pids-limit", _PIDS_LIMIT,
            "--read-only",
            "--tmpfs", "/tmp",
            "--security-opt", "no-new-privileges",
            "--cap-drop", "ALL",
        ]
        seccomp = os.environ.get("AICORP_SANDBOX_SECCOMP", "").strip()
        if seccomp:
            prof = Path(seccomp)
            if "unconfined" in seccomp.lower() or not prof.is_file():
                raise AicorpError(
                    f"AICORP_SANDBOX_SECCOMP must be an existing profile file, got {seccomp!r}")
            args += ["--security-opt", f"seccomp={host_path(prof)}"]
        # No custom profile: Docker's default seccomp profile applies.
        runtime = os.environ.get("AICORP_SANDBOX_RUNTIME", "").strip()
        if runtime:
            if not _RUNTIME_NAME.match(runtime):
                raise AicorpError(f"invalid AICORP_SANDBOX_RUNTIME {runtime!r}")
            args += ["--runtime", runtime]  # e.g. runsc (gVisor)
        return args

    @staticmethod
    def _workdir(cwd: str) -> str:
        rel = cwd.replace("\\", "/").strip("/")
        if rel in ("", "."):
            return "/workspace"
        if ".." in rel.split("/") or ":" in rel:
            raise AicorpError(f"cwd escapes the workspace: {cwd!r}")
        return f"/workspace/{rel}"

    @staticmethod
    def _env_args() -> list[str]:
        out: list[str] = []
        for k, v in CONTAINER_ENV.items():
            out += ["-e", f"{k}={v}"]
        return out

    def start_argv(self) -> list[str]:
        return ["docker", "run", "-d", "--name", self.name, *self._limits(),
                "-v", f"{host_path(self.root)}:/workspace", "-w", "/workspace",
                self.settings.sandbox_image, "sleep", "infinity"]

    def exec_argv(self, cmd: str, cwd: str = "") -> list[str]:
        return ["docker", "exec", *self._env_args(), "-w", self._workdir(cwd), self.name,
                "sh", "-c", cmd]

    def oneshot_argv(self, name: str, cmd: str, ro_mounts: dict[str, Path],
                     cwd: str = "") -> list[str]:
        # Workspace READ-ONLY here: this container also sees the ro_mounts (hidden tests),
        # so team code it imports must not be able to copy them into the workspace.
        mounts = ["-v", f"{host_path(self.root)}:/workspace:ro"]
        for mname, hpath in ro_mounts.items():
            if not _MOUNT_NAME.match(mname):
                raise AicorpError(f"invalid ro_mount name {mname!r}")
            mounts += ["-v", f"{host_path(hpath)}:{self.mount_path(mname)}:ro"]
        return ["docker", "run", "--rm", "--name", name, *self._limits(), *mounts,
                *self._env_args(), "-w", self._workdir(cwd), self.settings.sandbox_image,
                "sh", "-c", cmd]

    # -- lifecycle --

    @staticmethod
    def _docker(*args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["docker", *args], capture_output=True, text=True,
                              timeout=timeout, check=False)

    def _ensure_started(self) -> str | None:
        """Start the run container if needed. Returns an error message on failure."""
        with self._lock:
            if self._closed:
                return "sandbox is closed (the run finished)"
            if self._started:
                return None
            try:
                self._docker("rm", "-f", self.name)  # a stale container (crash, kill)
                res = subprocess.run(self.start_argv(), capture_output=True, text=True,
                                     timeout=120, check=False)
            except (OSError, subprocess.SubprocessError) as exc:
                return f"sandbox start failed: {exc}"
            if res.returncode != 0:
                return f"sandbox start failed: {(res.stderr or res.stdout or '').strip()}"
            self._started = True
        _log.info("sandbox.started run=%s container=%s image=%s", self.run_id, self.name,
                  self.settings.sandbox_image)
        self._on_event("sandbox.started", {"kind": "docker", "container": self.name,
                                           "image": self.settings.sandbox_image})
        return None

    def _kill(self, name: str, *, run_container: bool) -> None:
        """docker kill `name`; for the run container also remove it and mark it for
        lazy recreation."""
        try:
            self._docker("kill", name)
            if run_container:
                self._docker("rm", "-f", name)
        except (OSError, subprocess.SubprocessError):
            _log.warning("sandbox.kill failed run=%s container=%s", self.run_id, name,
                         exc_info=True)
        if run_container:
            with self._lock:
                self._started = False
        _log.info("sandbox.killed run=%s container=%s", self.run_id, name)
        self._on_event("sandbox.killed", {"container": name, "run_container": run_container})

    def run(self, cmd: str, *, timeout_s: float, output_cap: int,
            should_stop: Callable[[], bool] | None = None,
            ro_mounts: dict[str, Path] | None = None, cwd: str = "") -> ShellResult:
        workdir_err = None
        try:
            self._workdir(cwd)
        except AicorpError as exc:
            workdir_err = str(exc)
        err = workdir_err or self._ensure_started()
        if err is not None:
            return ShellResult(exit_code=125, output=redact(cap_tail(err, output_cap)),
                               timed_out=False)
        oneshot: str | None = None
        if ro_mounts:
            with self._lock:
                self._seq += 1
                oneshot = f"{self.name}-x{self._seq}"
            argv = self.oneshot_argv(oneshot, cmd, ro_mounts, cwd)
        else:
            argv = self.exec_argv(cmd, cwd)
        return self._run_argv(argv, oneshot, timeout_s, output_cap, should_stop)

    def _run_argv(self, argv: list[str], oneshot: str | None, timeout_s: float,
                  output_cap: int, should_stop: Callable[[], bool] | None) -> ShellResult:
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT)
        except OSError as exc:
            return ShellResult(exit_code=125, output=f"docker not runnable: {exc}",
                               timed_out=False)
        chunks: list[bytes] = []
        stdout = proc.stdout
        assert stdout is not None

        def _drain() -> None:  # read concurrently so a chatty command cannot fill the pipe
            try:
                for chunk in iter(lambda: stdout.read1(65536), b""):
                    chunks.append(chunk)  # noqa: PERF402 - keep partial output on error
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
                except Exception:  # noqa: BLE001 - a broken probe must not leave it running
                    killed = False
                if killed:
                    break
            if time.monotonic() >= deadline:
                timed_out = True
                break
        if timed_out or killed:
            if oneshot is not None:
                self._kill(oneshot, run_container=False)
            if oneshot is None or killed:  # the kill switch ends everything in the run
                self._kill(self.name, run_container=True)
            try:
                proc.kill()  # the local docker CLI client
            except OSError:
                pass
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
            return ShellResult(exit_code=-1, output=output, timed_out=timed_out,
                               killed=killed)
        return ShellResult(exit_code=proc.returncode, output=output, timed_out=False)

    def mount_path(self, name: str) -> str:
        return f"/mnt/{name}"

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._started = False
        try:
            self._docker("rm", "-f", self.name)
        except (OSError, subprocess.SubprocessError):
            _log.warning("sandbox.close failed run=%s container=%s", self.run_id,
                         self.name, exc_info=True)
            return
        _log.info("sandbox.closed run=%s container=%s", self.run_id, self.name)
        self._on_event("sandbox.closed", {"kind": "docker", "container": self.name})
