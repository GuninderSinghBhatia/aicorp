"""Command sandbox. Part C 2.11: every agent and tester command goes through a Sandbox.

Agent and tester commands run as ordinary processes on this computer, inside the run's
project folder (SubprocessSandbox): an allowlisted environment with no API keys or tokens,
kill-aware, output capped and redacted. It is NOT a security boundary: a command can read
what the Windows/Unix user running AI Corp can read and can reach the network. The owner
decided against container isolation (2026-12-03): projects are meant to be cloned from
GitHub and run on the owner's own machine.

Per-agent sandboxes (settings.sandbox_per_agent): one SubprocessSandbox per (run, owner),
each with a private scratch directory; the tester (owner "tester") is always separate from
the team. Limits: per-command wall time (settings.sandbox_wall_s) and the size of the
shared project workspace (settings.sandbox_workspace_mb); a limit hit emits
sandbox.limit_hit and is reported in the command output.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import re
import shutil
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from aicorp.config import Settings
from aicorp.errors import ToolDenied
from aicorp.tools.shell import ShellResult, run_command

_log = logging.getLogger("aicorp.sandbox")


class Sandbox(Protocol):
    kind: str  # "subprocess"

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
        ro_mounts: name -> host directory made available to this command at
        self.mount_path(name) (the host path; read-only is NOT enforced). Output is redacted
        and capped; timeout / should_stop kill the command (exit_code -1)."""
        ...

    def mount_path(self, name: str) -> str:
        """Where a ro_mount named `name` appears to the command (its host path)."""
        ...

    def close(self) -> None:
        """Stop everything this sandbox started (removes its scratch directory)."""
        ...


_SCRATCH_MAX_BYTES = 256 * 1024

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
    """Report a limit hit: a timeout (time) emits sandbox.limit_hit {limit, agent}."""
    if res.timed_out:
        emit("sandbox.limit_hit", {"limit": "time", "agent": owner or "", "seconds": timeout_s})
    return res


def dir_size_mb(root: Path) -> float:
    """Total size of the files under `root`, in MB (symlinks are not followed)."""
    total = 0
    for dp, _dn, fns in os.walk(root):
        for f in fns:
            try:
                total += os.lstat(os.path.join(dp, f)).st_size
            except OSError:
                continue
    return total / (1024 * 1024)


_FREEING = re.compile(r"^\s*(rm|rmdir|git\s+clean|find\b.*-delete)\b")


class WorkspaceGuard:
    """The disk limit also covers the shared project workspace: after each command of a
    per-agent sandbox the workspace size is measured; over `limit_mb` it emits
    sandbox.limit_hit (limit "disk") and further commands are refused until the workspace is
    under the limit again. Commands that only delete files (rm, rmdir, git clean) are still
    allowed, otherwise the agent could never get back under the limit."""

    def __init__(self, root: Path, limit_mb: float, size_fn: Callable[[Path], float] | None,
                 owner: str, emit: Callable[[str, dict[str, Any]], None]) -> None:
        self.root, self.limit_mb, self.owner, self.emit = root, limit_mb, owner, emit
        self.size_fn = size_fn or dir_size_mb
        self.over = False

    def before(self, cmd: str) -> ShellResult | None:
        if not self.over or _FREEING.match(cmd):
            return None
        size = self.size_fn(self.root)
        if size > self.limit_mb:
            return ShellResult(
                exit_code=125, timed_out=False,
                output=(f"[refused: the project workspace is {size:.0f} MB, over the "
                        f"{self.limit_mb:g} MB limit; delete files (rm) before running "
                        "other commands]"))
        self.over = False
        return None

    def after(self, res: ShellResult) -> ShellResult:
        size = self.size_fn(self.root)
        if size <= self.limit_mb:
            self.over = False
            return res
        self.over = True
        self.emit("sandbox.limit_hit", {"limit": "disk", "agent": self.owner,
                                        "scope": "workspace", "size_mb": round(size, 1),
                                        "limit_mb": self.limit_mb})
        return dataclasses.replace(
            res, output=res.output + f"\n[disk limit: the project workspace is {size:.0f} MB, "
            f"over the {self.limit_mb:g} MB limit; further commands are refused until you "
            "free space (rm)]")


class SubprocessSandbox:
    kind = "subprocess"

    def __init__(self, workspace_root: Path, *, owner: str | None = None,
                 scratch: Path | None = None, wall_s: float | None = None,
                 on_event: Callable[[str, dict[str, Any]], None] | None = None,
                 workspace_mb: float | None = None,
                 size_fn: Callable[[Path], float] | None = None) -> None:
        self.root = Path(workspace_root)
        self.owner = owner
        self.scratch = Path(scratch) if scratch is not None else None
        self.wall_s = wall_s
        self._on_event = on_event or (lambda _t, _p: None)
        self._mounts: dict[str, Path] = {}
        self.guard = (WorkspaceGuard(self.root, workspace_mb, size_fn, owner, self._on_event)
                      if owner and workspace_mb else None)

    def run(self, cmd: str, *, timeout_s: float, output_cap: int,
            should_stop: Callable[[], bool] | None = None,
            ro_mounts: dict[str, Path] | None = None, cwd: str = "") -> ShellResult:
        self._mounts.update(ro_mounts or {})
        where = self.root / cwd if cwd else self.root
        if self.wall_s:
            timeout_s = min(timeout_s, self.wall_s)
        if self.guard is not None and (refused := self.guard.before(cmd)) is not None:
            return refused
        res = run_command(cmd, where, timeout_s, output_cap, should_stop=should_stop)
        if self.owner is None:
            return res
        res = scan_limits(res, timeout_s=timeout_s, owner=self.owner, kind=self.kind,
                          emit=self._on_event)
        return self.guard.after(res) if self.guard is not None else res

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
    """The run's sandboxes: one shared SubprocessSandbox per run, plus (per-agent mode) one
    per (run, owner). The tester always has its own."""

    def __init__(self, settings: Settings, store: Any = None) -> None:
        self.settings = settings
        self.store = store  # when given, sandbox lifecycle changes become events
        self._lock = threading.RLock()
        self._by_run: dict[str, Sandbox] = {}
        self._by_owner: dict[tuple[str, str], Sandbox] = {}

    def _emit(self, run_id: str, type_: str, payload: dict[str, Any]) -> None:
        if self.store is None:
            return
        from aicorp.models.events import EventType

        try:
            self.store.events.emit(run_id, EventType(type_), "system", payload=payload)
        except Exception:  # noqa: BLE001 - the event log must never break a command
            _log.warning("could not emit %s for run %s", type_, run_id, exc_info=True)

    def kind(self) -> str:
        return "subprocess"

    def for_run(self, run_id: str, workspace_root: Path) -> Sandbox:
        with self._lock:
            sb = self._by_run.get(run_id)
            if sb is None:
                sb = SubprocessSandbox(workspace_root)
                _log.info("sandbox.created run=%s kind=%s", run_id, sb.kind)
                self._emit(run_id, "sandbox.started",
                           {"kind": "subprocess", "isolated": False,
                            "warning": HOST_SANDBOX_WARNING})
                _warn_host_sandbox_once()
                self._by_run[run_id] = sb
            return sb

    def effective_limits(self, requested: dict[str, Any] | None = None) -> dict[str, Any]:
        """Per-sandbox limits: the settings ceilings, lowered (never raised) by a request."""
        s = self.settings
        ceil: dict[str, Any] = {"wall_s": int(s.sandbox_wall_s), "disk_mb": int(s.sandbox_disk_mb)}
        out = dict(ceil)
        for k, v in (requested or {}).items():
            if v is not None and k in ceil:
                out[k] = min(v, ceil[k])
        return out

    def _owner_sandbox(self, run_id: str, workspace_root: Path, owner: str,
                       limits: dict[str, Any] | None = None) -> Sandbox:
        key = (run_id, owner)
        with self._lock:
            sb = self._by_owner.get(key)
            if sb is not None:
                return sb
            lim = self.effective_limits(limits)
            if owner == "tester" and not self.settings.sandbox_per_agent:
                lim["wall_s"] = 0  # the tester's own box, but its callers set their timeouts
            from aicorp.tools.test_runner import scratch_mkdtemp

            scratch = Path(scratch_mkdtemp(f"aicorp-scratch-{owner[:12]}-"))
            sb = SubprocessSandbox(
                workspace_root, owner=owner, scratch=scratch, wall_s=lim["wall_s"],
                workspace_mb=self.settings.sandbox_workspace_mb,
                on_event=lambda t, p: self._emit(
                    run_id, t, {"kind": "subprocess", **p, "owner": owner}))
            self._by_owner[key] = sb
        self._emit(run_id, "sandbox.started",
                   {"kind": "subprocess", "owner": owner, "isolated": False,
                    "limits": lim, "warning": HOST_SANDBOX_WARNING})
        _warn_host_sandbox_once()
        return sb

    def for_owner(self, run_id: str, workspace_root: Path, owner: str | None) -> Sandbox:
        """The sandbox of an agent id or "tester". The tester ("tester") ALWAYS gets its own
        sandbox, never the team's. Other owners: settings.sandbox_per_agent off (or no
        owner) -> the run's single sandbox; on -> one sandbox per (run, owner)."""
        if owner == "tester" or (self.settings.sandbox_per_agent and owner):
            return self._owner_sandbox(run_id, workspace_root, owner)  # type: ignore[arg-type]
        return self.for_run(run_id, workspace_root)

    def create(self, run_id: str, workspace_root: Path, owner: str,
               limits: dict[str, Any] | None = None) -> tuple[Sandbox, str]:
        """sandbox_create: the owner's own sandbox (recreated when limits are given and one
        exists). Returns (sandbox, note)."""
        if not self.settings.sandbox_per_agent:
            return (self.for_run(run_id, workspace_root),
                    "per-agent sandboxes are off: you share the run's sandbox, limits unchanged")
        if limits and (run_id, owner) in self._by_owner:
            self.destroy_owner(run_id, owner, "recreated with new limits")
        return self._owner_sandbox(run_id, workspace_root, owner, limits), "ready"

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
        """Kill switch and run end: destroy every sandbox of the run (the shared one and
        each agent's). Returns how many; emits sandbox.destroyed for each."""
        with self._lock:
            shared = self._by_run.pop(run_id, None)
            owned = [(o, self._by_owner.pop((r, o))) for (r, o) in list(self._by_owner)
                     if r == run_id]
        count = 0
        if shared is not None:
            self._destroy(run_id, None, shared, reason)
            self._emit(run_id, "sandbox.closed", {"kind": "subprocess"})
            count += 1
        for owner, sb in owned:
            self._destroy(run_id, owner, sb, reason)
            count += 1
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
            self._emit(run_id, "sandbox.closed", {"kind": "subprocess"})
        for owner, osb in owned:
            osb.close()
            self._emit(run_id, "sandbox.closed", {"kind": "subprocess", "owner": owner})


def sandbox_for(services: object, run_id: str, owner: str | None = None) -> Sandbox:
    """The sandbox for `owner` in this run (services.sandboxes), or a SubprocessSandbox when
    services has no manager (unit tests). `owner` is an agent id, or "tester" for the
    independent tester's own sandbox."""
    ws = services.workspaces.get(run_id)  # type: ignore[attr-defined]
    mgr = getattr(services, "sandboxes", None)
    if mgr is None:
        return SubprocessSandbox(ws.root)
    for_owner = getattr(mgr, "for_owner", None)
    if for_owner is None:  # a manager with one sandbox per run (a fake)
        return mgr.for_run(run_id, ws.root)
    return for_owner(run_id, ws.root, owner)


HOST_SANDBOX_WARNING = (
    "agent code runs on this computer, in the project folder: it can read your files and "
    "reach the network. Review what a project does before running it yourself.")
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
