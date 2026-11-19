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

V7 (docs/sandbox-and-github.md, stream S1):
- settings.sandbox_per_agent: one sandbox per (run, owner) via SandboxManager.for_owner
  (docker: container `aicorp-<run>-<owner>`; subprocess: a private scratch dir). The tester
  (owner "tester") is separate from every team sandbox. Only the project workspace is shared;
  each sandbox also has a private writable scratch area of settings.sandbox_disk_mb
  (docker: a size-limited tmpfs at /scratch).
- Limits (cpus, memory, per-command wall time, scratch disk) come from the settings and may be
  lowered per sandbox (sandbox_create), never raised. A limit hit emits sandbox.limit_hit and
  is reported in the command output.
- Network: `--network none`; with settings.sandbox_network_allow the sandbox joins an
  internal docker network and reaches the world only through the in-process allowlisting
  proxy (workspace/egress.py). That docker network wiring is NOT tested against a daemon.
- Docker runtime is billed to the agent (MeteredSandbox, ledger.charge_sandbox); the
  subprocess fallback is free.
"""

from __future__ import annotations

import base64
import dataclasses
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from aicorp.config import Settings
from aicorp.errors import AicorpError, Halted, ToolDenied, TurnAborted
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


_SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmg]?)b?\s*$", re.I)
_SCRATCH_MAX_BYTES = 256 * 1024


def parse_memory_mb(value: str | int | float) -> int:
    """"1g" -> 1024, "512m" -> 512, "2048" -> 2048 (a bare number is MB)."""
    m = _SIZE.match(str(value))
    if not m:
        raise AicorpError(f"cannot parse a memory size from {value!r}")
    n, unit = float(m.group(1)), m.group(2).lower()
    mb = n * {"": 1, "m": 1, "k": 1 / 1024, "g": 1024}[unit]
    return max(int(mb), 1)


def scratch_rel(path: str) -> str | None:
    """`/scratch/a/b` -> "a/b" (validated, no traversal); None when `path` is not under
    /scratch. A bare "/scratch" is the scratch root ("")."""
    norm = path.replace("\\", "/")
    if norm.rstrip("/") == "/scratch":
        return ""
    if not norm.startswith("/scratch/"):
        return None
    if "\x00" in path or ":" in path:
        raise ToolDenied(f"path not allowed: {path!r}")
    parts = [p for p in norm[len("/scratch/"):].split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ToolDenied(f"path not allowed: {path!r} (no '..')")
    return "/".join(parts)


def scan_limits(res: ShellResult, *, timeout_s: float, owner: str | None, kind: str,
                emit: Callable[[str, dict[str, Any]], None]) -> ShellResult:
    """Report a limit hit: a timeout (time), SIGKILL from the memory cgroup (memory, docker
    exit 137) or a full scratch disk (disk) emits sandbox.limit_hit {limit, agent} and gets a
    clear line in the output so the agent knows why its command died."""
    who = owner or ""
    if res.timed_out:
        emit("sandbox.limit_hit", {"limit": "time", "agent": who, "seconds": timeout_s})
        return res
    if kind == "docker" and res.exit_code == 137 and not res.killed:
        emit("sandbox.limit_hit", {"limit": "memory", "agent": who})
        return dataclasses.replace(
            res, output=res.output + "\n[killed: memory limit exceeded (SIGKILL, exit 137)]")
    if kind == "docker" and "No space left on device" in res.output:
        emit("sandbox.limit_hit", {"limit": "disk", "agent": who})
        return dataclasses.replace(
            res, output=res.output + "\n[disk limit reached: no space left in /scratch]")
    return res


class SubprocessSandbox:
    kind = "subprocess"

    def __init__(self, workspace_root: Path, *, owner: str | None = None,
                 scratch: Path | None = None, wall_s: float | None = None,
                 on_event: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        self.root = Path(workspace_root)
        self.owner = owner
        self.scratch = Path(scratch) if scratch is not None else None
        self.wall_s = wall_s
        self._on_event = on_event or (lambda _t, _p: None)
        self._mounts: dict[str, Path] = {}

    def run(self, cmd: str, *, timeout_s: float, output_cap: int,
            should_stop: Callable[[], bool] | None = None,
            ro_mounts: dict[str, Path] | None = None, cwd: str = "") -> ShellResult:
        self._mounts.update(ro_mounts or {})
        where = self.root / cwd if cwd else self.root
        if self.wall_s:
            timeout_s = min(timeout_s, self.wall_s)
        res = run_command(cmd, where, timeout_s, output_cap, should_stop=should_stop)
        if self.owner is None:
            return res
        return scan_limits(res, timeout_s=timeout_s, owner=self.owner, kind=self.kind,
                           emit=self._on_event)

    def mount_path(self, name: str) -> str:
        return str(self._mounts[name])

    # -- private scratch area (a host directory in this dev fallback) --

    def _scratch_file(self, rel: str) -> Path:
        if self.scratch is None:
            raise ToolDenied("this sandbox has no private scratch area")
        base = self.scratch.resolve()
        target = base.joinpath(*[p for p in rel.split("/") if p]).resolve()
        if not target.is_relative_to(base) or target == base:
            raise ToolDenied(f"path not allowed inside /scratch: {rel!r}")
        return target

    def read_scratch(self, rel: str) -> str:
        f = self._scratch_file(rel)
        if not f.is_file():
            raise FileNotFoundError(f"no such file: /scratch/{rel}")
        return f.read_text(encoding="utf-8", errors="replace")

    def write_scratch(self, rel: str, content: str) -> None:
        f = self._scratch_file(rel)
        data = content.encode("utf-8")
        if len(data) > _SCRATCH_MAX_BYTES:
            raise ToolDenied(f"content too large ({len(data)} bytes, max {_SCRATCH_MAX_BYTES})")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)

    def close(self) -> None:
        if self.scratch is not None:
            shutil.rmtree(self.scratch, ignore_errors=True)


class SandboxManager:
    """One sandbox per run. settings.sandbox picks the kind ("auto" -> docker when the
    daemon answers, else subprocess). "docker" with the daemon down is an error, never a
    silent fallback."""

    def __init__(self, settings: Settings, store: Any = None) -> None:
        self.settings = settings
        self.store = store  # V3: when given, sandbox lifecycle changes become events
        self._lock = threading.Lock()
        self._by_run: dict[str, Sandbox] = {}
        self._by_owner: dict[tuple[str, str], Sandbox] = {}  # V7 per-agent
        self._proxy: Any = None  # V7 egress proxy (workspace/egress.py), started lazily
        self.ledger: Any = None  # V7: bound by sandbox_for / lazily built; bills sandbox time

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

    # ---- V7: per-agent sandboxes (docs/sandbox-and-github.md) ----

    def bind_ledger(self, ledger: Any) -> None:
        """The services' ledger: sandbox runtime is billed (and capped) through it, so the
        reservation rules of the token budget apply."""
        if ledger is not None:
            self.ledger = ledger

    def _billing_ledger(self) -> Any:
        if self.ledger is None and self.store is not None:
            from aicorp.governance.ledger import BudgetLedger

            self.ledger = BudgetLedger(self.store, self.settings)
        return self.ledger

    def effective_limits(self, requested: dict[str, Any] | None = None) -> dict[str, Any]:
        """Per-sandbox limits: the settings ceilings, lowered (never raised) by a request."""
        s = self.settings
        ceil: dict[str, Any] = {
            "cpus": float(s.sandbox_cpus), "memory_mb": parse_memory_mb(s.sandbox_memory),
            "wall_s": int(s.sandbox_wall_s), "disk_mb": int(s.sandbox_disk_mb)}
        out = dict(ceil)
        for k, v in (requested or {}).items():
            if v is not None and k in ceil:
                out[k] = min(v, ceil[k])
        return out

    def _require_docker(self) -> None:
        if self.settings.sandbox == "docker" and not docker_available():
            raise AicorpError(
                "AICORP_SANDBOX=docker but the Docker daemon is not answering "
                "(`docker info` failed). Start Docker and build the image "
                f"{self.settings.sandbox_image!r} (see docker/README.md), or set "
                "AICORP_SANDBOX=auto or subprocess.")

    def _proxy_url(self) -> str | None:
        """Start the egress proxy on first use; None when no allowlist is configured."""
        allow = [h for h in self.settings.sandbox_network_allow if h and h.strip()]
        if not allow:
            return None
        with self._lock:
            if self._proxy is None:
                from aicorp.workspace.egress import EgressProxy

                self._proxy = EgressProxy(allow, host="0.0.0.0").start()  # noqa: S104
                _log.info("egress proxy listening on port %s allow=%s", self._proxy.port, allow)
            return f"http://host.docker.internal:{self._proxy.port}"

    def stop_proxy(self) -> None:
        with self._lock:
            proxy, self._proxy = self._proxy, None
        if proxy is not None:
            proxy.stop()

    def _docker_owner(self, run_id: str, workspace_root: Path, owner: str,
                      limits: dict[str, Any]) -> Sandbox:
        return DockerSandbox(run_id, workspace_root, self.settings,
                             on_event=lambda t, p: self._emit(
                                 run_id, t, {"kind": "docker", **p, "owner": owner}),
                             owner=owner, limits=limits, proxy_url=self._proxy_url())

    def _owner_sandbox(self, run_id: str, workspace_root: Path, owner: str,
                       limits: dict[str, Any] | None = None) -> Sandbox:
        key = (run_id, owner)
        with self._lock:
            sb = self._by_owner.get(key)
            if sb is not None:
                return sb
            self._require_docker()
            lim = self.effective_limits(limits)
            if self.kind() == "docker":
                sb = self._docker_owner(run_id, workspace_root, owner, lim)
                self._by_owner[key] = sb
                return sb  # sandbox.started is emitted when the container actually starts
            from aicorp.tools.test_runner import scratch_mkdtemp

            scratch = Path(scratch_mkdtemp(f"aicorp-scratch-{owner[:12]}-"))
            sb = SubprocessSandbox(
                workspace_root, owner=owner, scratch=scratch, wall_s=lim["wall_s"],
                on_event=lambda t, p: self._emit(
                    run_id, t, {"kind": "subprocess", **p, "owner": owner}))
            self._by_owner[key] = sb
        self._emit(run_id, "sandbox.started",
                   {"kind": "subprocess", "owner": owner, "isolated": False,
                    "limits": lim, "warning": HOST_SANDBOX_WARNING})
        _warn_host_sandbox_once()
        return sb

    def for_owner(self, run_id: str, workspace_root: Path, owner: str | None) -> Sandbox:
        """The sandbox of an agent id or "tester". settings.sandbox_per_agent off (or no
        owner): the run's single sandbox, as before. On: one sandbox per (run, owner); the
        tester is separate from every team sandbox. Docker sandboxes come back wrapped so
        their runtime is billed to the owner."""
        if not self.settings.sandbox_per_agent or not owner:
            sb = self.for_run(run_id, workspace_root)
        else:
            sb = self._owner_sandbox(run_id, workspace_root, owner)
        if owner and getattr(sb, "kind", "") == "docker":
            return MeteredSandbox(sb, self, run_id, owner)  # type: ignore[return-value]
        return sb

    def create(self, run_id: str, workspace_root: Path, owner: str,
               limits: dict[str, Any] | None = None) -> tuple[Sandbox, str]:
        """sandbox_create: the owner's own sandbox (recreated when limits are given and one
        exists). Returns (sandbox, note)."""
        if not self.settings.sandbox_per_agent:
            return (self.for_run(run_id, workspace_root),
                    "per-agent sandboxes are off: you share the run's sandbox, limits unchanged")
        if limits and (run_id, owner) in self._by_owner:
            self.destroy_owner(run_id, owner, "recreated with new limits")
        sb = self._owner_sandbox(run_id, workspace_root, owner, limits)
        start = getattr(sb, "start", None)
        if callable(start):
            err = start()
            if err:
                raise AicorpError(err)
        return sb, "ready"

    def owner_sandbox_exists(self, run_id: str, owner: str) -> bool:
        with self._lock:
            return (run_id, owner) in self._by_owner

    def sandboxes_of(self, run_id: str) -> list[tuple[str | None, Sandbox]]:
        with self._lock:
            out: list[tuple[str | None, Sandbox]] = []
            if run_id in self._by_run:
                out.append((None, self._by_run[run_id]))
            out += [(o, sb) for (r, o), sb in self._by_owner.items() if r == run_id]
            return out

    def destroy_owner(self, run_id: str, owner: str, reason: str = "") -> bool:
        """Destroy one owner's sandbox (HR on retire/stale, sandbox_destroy). Emits
        sandbox.destroyed. True when there was one (with per-agent sandboxes off the owner
        has none of its own and nothing is destroyed)."""
        with self._lock:
            sb = self._by_owner.pop((run_id, owner), None)
        if sb is None:
            return False
        self._destroy(run_id, owner, sb, reason)
        return True

    def _destroy(self, run_id: str, owner: str | None, sb: Sandbox, reason: str) -> None:
        try:
            sb.close()
        except Exception:  # noqa: BLE001 - destroying must always finish
            _log.warning("sandbox close failed run=%s owner=%s", run_id, owner, exc_info=True)
        _log.info("sandbox.destroyed run=%s owner=%s kind=%s reason=%s", run_id, owner,
                  sb.kind, reason)
        self._emit(run_id, "sandbox.destroyed",
                   {"owner": owner or "", "kind": sb.kind, "reason": reason})

    def destroy_all(self, run_id: str, reason: str = "") -> int:
        """Kill switch and run end: stop and destroy every sandbox of the run (the shared
        one and each agent's). Returns how many; emits sandbox.destroyed for each."""
        with self._lock:
            shared = self._by_run.pop(run_id, None)
            owned = [(o, self._by_owner.pop((r, o))) for (r, o) in list(self._by_owner)
                     if r == run_id]
        count = 0
        if shared is not None:
            self._destroy(run_id, None, shared, reason)
            if shared.kind == "subprocess":
                self._emit(run_id, "sandbox.closed", {"kind": "subprocess"})
            count += 1
        for owner, sb in owned:
            self._destroy(run_id, owner, sb, reason)
            count += 1
        with self._lock:
            idle = not self._by_run and not self._by_owner
        if idle:
            self.stop_proxy()
        return count

    def close(self, run_id: str) -> None:
        """Stop the run's team sandboxes (the shared one and every agent's, NOT the
        tester's) so the workspace is quiescent. They are recreated lazily."""
        with self._lock:
            sb = self._by_run.pop(run_id, None)
            owned = [(o, self._by_owner.pop((r, o))) for (r, o) in list(self._by_owner)
                     if r == run_id and o != "tester"]
        if sb is not None:
            sb.close()
            if sb.kind == "subprocess":
                self._emit(run_id, "sandbox.closed", {"kind": "subprocess"})
        for owner, osb in owned:
            osb.close()
            if osb.kind == "subprocess":
                self._emit(run_id, "sandbox.closed", {"kind": "subprocess", "owner": owner})


class MeteredSandbox:
    """A docker sandbox seen by one owner: every command is billed to that agent at
    settings.sandbox_usd_per_second, and its timeout is capped by what the agent and the
    company can still afford, so the hard budget cap holds (V1-V5 reservation rules). All
    other attributes (kind, root, mount_path, close, ...) delegate to the real sandbox."""

    def __init__(self, inner: Sandbox, mgr: SandboxManager, run_id: str, owner: str) -> None:
        self._inner = inner
        self._mgr = mgr
        self._run_id = run_id
        self._owner = owner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def _agent_id(self) -> str | None:
        store = self._mgr.store
        if store is None:
            return None
        try:
            if self._owner == "tester":
                return next((a.id for a in store.list_agents(self._run_id)
                             if a.role == "tester"), None)
            return store.get_agent(self._owner).id
        except Exception:  # noqa: BLE001 - an unknown owner is simply not billed
            return None

    def run(self, cmd: str, *, timeout_s: float, output_cap: int,
            should_stop: Callable[[], bool] | None = None,
            ro_mounts: dict[str, Path] | None = None, cwd: str = "") -> ShellResult:
        mgr = self._mgr
        rate = mgr.settings.sandbox_usd_per_second
        ledger = mgr._billing_ledger()
        agent_id = self._agent_id()

        def go(t: float) -> ShellResult:
            return self._inner.run(cmd, timeout_s=t, output_cap=output_cap,
                                   should_stop=should_stop, ro_mounts=ro_mounts, cwd=cwd)

        if ledger is None or agent_id is None or rate <= 0:
            return go(timeout_s)
        store = mgr.store
        spec = store.get_agent(agent_id)
        free = min(ledger.agent_remaining(spec) - ledger.agent_reserved(agent_id),
                   ledger.company_remaining(self._run_id) - ledger.reserved(self._run_id))
        affordable = int(max(free, 0.0) / rate)
        timeout = min(timeout_s, float(affordable))
        if timeout < 1:
            mgr._emit(self._run_id, "sandbox.limit_hit",
                      {"limit": "budget", "agent": self._owner})
            return ShellResult(
                exit_code=125, timed_out=False,
                output="[sandbox refused: not enough budget left to pay for sandbox time]")
        try:
            hold = ledger.reserve(self._run_id, agent_id, timeout * rate)
        except (TurnAborted, Halted):
            mgr._emit(self._run_id, "sandbox.limit_hit",
                      {"limit": "budget", "agent": self._owner})
            return ShellResult(
                exit_code=125, timed_out=False,
                output="[sandbox refused: not enough budget left to pay for sandbox time]")
        t0 = time.monotonic()
        try:
            res = go(timeout)
        except BaseException:
            ledger.charge_sandbox(agent_id, time.monotonic() - t0, run_id=self._run_id,
                                  reservation=hold)
            raise
        ledger.charge_sandbox(agent_id, time.monotonic() - t0, run_id=self._run_id,
                              reservation=hold)
        if timeout < timeout_s and res.timed_out:
            res = dataclasses.replace(
                res, output=res.output + "\n[the time limit was cut to what your budget "
                                         "can pay for]")
        return res


def sandbox_for(services: object, run_id: str, owner: str | None = None) -> Sandbox:
    """The sandbox for `owner` in this run (services.sandboxes), or a SubprocessSandbox when
    services has no manager (unit tests).

    V7 (docs/sandbox-and-github.md): `owner` is an agent id, or "tester" for the independent
    tester's own sandbox. With settings.sandbox_per_agent off (the default) every owner
    shares the run's sandbox, exactly as before. With it on, each owner gets its own
    container; the project workspace is the only thing they share."""
    ws = services.workspaces.get(run_id)  # type: ignore[attr-defined]
    mgr = getattr(services, "sandboxes", None)
    if mgr is None:
        return SubprocessSandbox(ws.root)
    # A manager without the V7 methods (an older fake, a custom one) is one sandbox per run.
    bind = getattr(mgr, "bind_ledger", None)
    if callable(bind):
        bind(getattr(services, "ledger", None))
    for_owner = getattr(mgr, "for_owner", None)
    if for_owner is None:
        return mgr.for_run(run_id, ws.root)
    return for_owner(run_id, ws.root, owner)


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


def container_name(run_id: str, owner: str | None = None) -> str:
    """`aicorp-<run_id lowercased>`, with characters docker rejects replaced by '-'; with an
    owner (V7, per-agent sandboxes) `aicorp-<run>-<owner>`."""
    name = "aicorp-" + re.sub(r"[^a-z0-9_.-]", "-", run_id.lower())
    if owner:
        name += "-" + re.sub(r"[^a-z0-9_.-]", "-", owner.lower())
    return name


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
                 on_event: Callable[[str, dict[str, Any]], None] | None = None, *,
                 owner: str | None = None, limits: dict[str, Any] | None = None,
                 proxy_url: str | None = None) -> None:
        self._on_event = on_event or (lambda _t, _p: None)
        self.run_id = run_id
        self.root = Path(workspace_root)
        self.settings = settings
        self.owner = owner  # V7: set -> a per-agent sandbox with a private /scratch tmpfs
        self.limits = dict(limits or {})
        self.proxy_url = proxy_url  # V7: set -> egress through the allowlisting proxy
        self.wall_s: float | None = self.limits.get("wall_s") if owner else None
        self.name = container_name(run_id, owner)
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
        mem = f"{self.limits['memory_mb']}m" if "memory_mb" in self.limits else str(
            s.sandbox_memory)
        cpus = f"{self.limits['cpus']:g}" if "cpus" in self.limits else str(s.sandbox_cpus)
        if self.proxy_url:
            # Deny by default stays true: the internal network has no route out, only the
            # allowlisting proxy on the host is reachable (via host.docker.internal).
            net = ["--network", self.network_name(),
                   "--add-host", "host.docker.internal:host-gateway"]
        else:
            net = ["--network", "none"]
        args = [
            *net,
            "--user", SANDBOX_USER,
            "--cpus", cpus,
            "--memory", mem,
            "--memory-swap", mem,  # no swap
            "--pids-limit", _PIDS_LIMIT,
            "--read-only",
            "--tmpfs", "/tmp",
            "--security-opt", "no-new-privileges",
            "--cap-drop", "ALL",
        ]
        if self.owner:  # private, size-limited scratch area (the disk limit)
            disk = int(self.limits.get("disk_mb") or s.sandbox_disk_mb)
            args += ["--tmpfs", f"/scratch:rw,size={disk}m,mode=0700,uid=1000,gid=1000"]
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

    def network_name(self) -> str:
        return getattr(self.settings, "sandbox_network_name", "") or "aicorp-egress"

    def _env(self) -> dict[str, str]:
        """The container's whole environment: the allowlist, plus the proxy variables when
        an egress allowlist is configured. Never the host's environment, never a secret."""
        env = dict(CONTAINER_ENV)
        if self.proxy_url:
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                env[k] = self.proxy_url
            env["NO_PROXY"] = "localhost,127.0.0.1"
        return env

    def _env_args(self) -> list[str]:
        out: list[str] = []
        for k, v in self._env().items():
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
                if self.proxy_url:  # idempotent: "already exists" is fine
                    self._docker("network", "create", "--internal", self.network_name())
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

    def start(self) -> str | None:
        """Start the container now (sandbox_create). Returns an error message or None."""
        return self._ensure_started()

    def run(self, cmd: str, *, timeout_s: float, output_cap: int,
            should_stop: Callable[[], bool] | None = None,
            ro_mounts: dict[str, Path] | None = None, cwd: str = "") -> ShellResult:
        if self.wall_s:
            timeout_s = min(timeout_s, self.wall_s)
        res = self._run(cmd, timeout_s=timeout_s, output_cap=output_cap,
                        should_stop=should_stop, ro_mounts=ro_mounts, cwd=cwd)
        if self.owner is None:
            return res
        return scan_limits(res, timeout_s=timeout_s, owner=self.owner, kind=self.kind,
                           emit=self._on_event)

    # -- private scratch area (/scratch tmpfs; reached through docker exec) --

    def read_scratch(self, rel: str) -> str:
        res = self.run(f"cat -- {shlex.quote('/scratch/' + rel)}", timeout_s=30,
                       output_cap=100_000)
        if res.exit_code != 0:
            raise FileNotFoundError(f"cannot read /scratch/{rel}: {res.output.strip()}")
        return res.output

    def write_scratch(self, rel: str, content: str) -> None:
        data = content.encode("utf-8")
        if len(data) > _SCRATCH_MAX_BYTES:
            raise ToolDenied(f"content too large ({len(data)} bytes, max {_SCRATCH_MAX_BYTES})")
        target = shlex.quote("/scratch/" + rel)
        b64 = base64.b64encode(data).decode("ascii")
        res = self.run(f'mkdir -p "$(dirname {target})" && printf %s {b64} | base64 -d > {target}',
                       timeout_s=30, output_cap=10_000)
        if res.exit_code != 0:
            raise ToolDenied(f"cannot write /scratch/{rel}: {res.output.strip()}")

    def _run(self, cmd: str, *, timeout_s: float, output_cap: int,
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
