"""Project upload to the owner's GitHub (docs/github-integration.md, docs/superpowers/specs/
2026-12-03-github-backup-design.md).

Every project gets ONE repo in the connected GitHub account, named after the project. This
service makes sure of it even when no agent calls a repo tool: on the first upload it
creates the project repo itself (the same repo.created event the agents' repo tools read,
so builders and fixers then push branches and open PRs into it), and it uploads the run's
host git history:

- while the run works (first commit, each new tester verdict, then at most every 10
  minutes): the current state, with history, to the branch `aicorp/snapshot`;
- when the run ends: the same, and the final state to `main` when no PR was merged into
  it (a merged PR means `main` already holds the reviewed work and is left alone).

The kill switch stops every upload: a killed run uploads nothing more.

The history uploaded is <home>/git/<run_id>, outside the workspace, so agent code cannot
plant hooks or config in it; the push runs through GitHubBackend._run_git (hooks and
fsmonitor off, no system or global config, the token only in that one subprocess's
environment). Secret-looking content in the latest files refuses the upload. A failure
never raises into a run: it becomes a backup.failed event.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from aicorp import github_account
from aicorp.models.events import EventType
from aicorp.redact import find_secrets, redact
from aicorp.repos.github import GitHubBackend, GitRunner, Transport
from aicorp.repos.manager import RepoDenied

_log = logging.getLogger(__name__)

THROTTLE_S = 600.0  # at most one mid-run upload per run every 10 minutes
SNAPSHOT_BRANCH = "aicorp/snapshot"
SYSTEM = "system"
# scan(run_id) -> [(path, [kinds])] of secret-looking files in the latest snapshot
Scanner = Callable[[str], "list[tuple[str, list[str]]]"]


def repo_name(goal: str, run_id: str = "") -> str:
    """The project's repo name: "Build a todo app with tests" -> "build-a-todo-app-with-tests"."""
    slug = re.sub(r"[^a-z0-9]+", "-", (goal or "").lower()).strip("-")[:60].strip("-")
    return slug or f"project-{run_id[:6].lower()}"


class _Backend(GitHubBackend):
    def push_head(self, name: str, git_dir: str, branches: list[str]) -> str:
        specs = [f"+HEAD:refs/heads/{b}" for b in branches]
        rc, _, err = self._run_git(git_dir, "push", "-q", self._url(name), *specs)
        if rc != 0:
            raise RepoDenied(self._scrub(f"git push failed: {err.strip()[-300:]}"))
        rc, out, _ = self._run_git(git_dir, "rev-parse", "HEAD")
        return out.strip() if rc == 0 else ""

    def web_url(self, name: str) -> str:
        return f"{self.git_host}/{self.org}/{name}"


class BackupService:
    def __init__(self, settings: Any, store: Any, *, transport: Transport | None = None,
                 git_runner: GitRunner | None = None, scan: Scanner | None = None) -> None:
        self.settings = settings
        self.store = store
        self._transport = transport
        self._git_runner = git_runner
        self._scan = scan or self._scan_workspace
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self._last: dict[str, float] = {}  # run_id -> monotonic time of the last attempt
        self._verdict_seq: dict[str, int] = {}  # run_id -> verdict seq covered by an upload

    # -- queries --
    def repo_of(self, run_id: str) -> dict[str, Any] | None:
        evts = self.store.events.query(run_id, types=[EventType.BACKUP_PUSHED])
        return dict(evts[-1].payload) if evts else None

    def _lock(self, run_id: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(run_id, threading.Lock())

    def _latest_verdict_seq(self, run_id: str) -> int:
        evts = self.store.events.query(run_id, types=[EventType.TEST_VERDICT])
        return int(evts[-1].seq or 0) if evts else 0

    def _killed(self, run_id: str) -> bool:
        try:
            return bool(self.store.is_killed(run_id))
        except Exception:  # noqa: BLE001 - unknown state fails closed
            return True

    def _scan_workspace(self, run_id: str) -> list[tuple[str, list[str]]]:
        from aicorp.workspace.manager import Workspace

        from aicorp.workspace.manager import run_root

        root = run_root(self.settings, run_id)
        ws = Workspace(run_id, root, Path(self.settings.home) / "git" / run_id)
        leaks = []
        for path, text in ws.tree_blobs("HEAD"):
            if kinds := find_secrets(text):
                leaks.append((path, list(kinds)))
        return leaks

    def _project_repo(self, run_id: str, be: _Backend) -> str:
        """The run's project repo, created now (and announced as repo.created) if needed."""
        created = self.store.events.query(run_id, types=[EventType.REPO_CREATED])
        if created:
            return str(created[-1].payload["repo"])
        run = self.store.get_run(run_id)
        base = repo_name(getattr(run, "goal", ""), run_id)
        last_err: Exception | None = None
        for name in (base, f"{base}-{run_id[-6:].lower()}"):
            try:
                info = be.create_repo(name, private=True)
            except RepoDenied as exc:
                last_err = exc
                if "422" in str(exc) or "exist" in str(exc).lower():
                    continue  # the name is taken in this account: try the run-suffixed one
                raise
            self.store.events.emit(run_id, EventType.REPO_CREATED, SYSTEM, payload={
                "repo": info.name, "url": info.url, "private": info.private, "by": "aicorp"})
            return info.name
        raise RepoDenied(f"could not create a repo for this project: {last_err}")

    # -- the upload --
    def backup(self, run_id: str, reason: str) -> dict[str, Any] | None:
        """Upload the run now (blocking). None when GitHub is off, the run was killed, or
        there is nothing to upload yet; else {"ok": ..., ...}. Never raises."""
        if self._killed(run_id):
            return None
        git_dir = Path(self.settings.home) / "git" / run_id
        if not (git_dir / "HEAD").exists():
            return None
        with self._lock(run_id):
            self._last[run_id] = time.monotonic()
            try:
                conn = github_account.connection(self.settings.home, transport=self._transport)
            except Exception as exc:  # noqa: BLE001
                return self._failed(run_id, "", reason, str(exc), None)
            if conn is None:
                return None
            tok, owner, kind = conn
            name = ""
            try:
                from aicorp.repos.github import urllib_transport

                kw: dict[str, Any] = {"transport": self._transport or urllib_transport}
                if self._git_runner is not None:
                    kw["git_runner"] = self._git_runner
                be = _Backend(self.settings, token=tok, owner=owner, owner_kind=kind, **kw)
                name = self._project_repo(run_id, be)
                leaks = self._scan(run_id)
                if leaks:
                    raise RepoDenied("refused: secret-looking content in " + ", ".join(
                        f"{p} ({'/'.join(k)})" for p, k in leaks[:10]) + "; remove it first")
                if self._killed(run_id):  # the kill switch may have fired meanwhile
                    return None
                branches = [SNAPSHOT_BRANCH]
                final = reason == "run end"
                merged = self.store.events.query(run_id, types=[EventType.REPO_MERGED])
                if final and not merged:
                    branches.append("main")
                verdict_seq = self._latest_verdict_seq(run_id)
                sha = be.push_head(name, str(git_dir), branches)
            except Exception as exc:  # noqa: BLE001 - an upload must never break a run
                return self._failed(run_id, name, reason, str(exc), tok)
            self._verdict_seq[run_id] = verdict_seq
            payload = {"repo": name, "url": be.web_url(name), "reason": reason, "sha": sha,
                       "owner": owner, "branches": branches}
            self.store.events.emit(run_id, EventType.BACKUP_PUSHED, SYSTEM, payload=payload)
            return {"ok": True, **payload}

    def _failed(self, run_id: str, name: str, reason: str, error: str,
                tok: str | None) -> dict[str, Any]:
        err = redact(error)
        if tok:
            err = err.replace(tok, "…")
        err = err[:400]
        self.store.events.emit(run_id, EventType.BACKUP_FAILED, SYSTEM,
                               payload={"repo": name, "reason": reason, "error": err})
        _log.warning("GitHub upload of run %s failed: %s", run_id, err)
        return {"ok": False, "repo": name, "error": err}

    def on_commit(self, run_id: str) -> None:
        """After an agent turn's commit: upload in the background when it is the first
        upload, a new tester verdict arrived, or THROTTLE_S passed. Never raises."""
        try:
            if github_account.ready(self.settings.home) is None or self._killed(run_id):
                return
            last = self._last.get(run_id)
            fresh_verdict = self._latest_verdict_seq(run_id) > self._verdict_seq.get(run_id, 0)
            if last is not None and not fresh_verdict and time.monotonic() - last < THROTTLE_S:
                return
            if self._lock(run_id).locked():
                return  # one upload at a time; the next commit tries again
            reason = "tester verdict" if fresh_verdict else "progress"
            self._last[run_id] = time.monotonic()
            threading.Thread(target=self.backup, args=(run_id, reason), daemon=True,
                             name=f"backup-{run_id[:8]}").start()
        except Exception:  # noqa: BLE001
            _log.warning("upload scheduling failed for run %s", run_id, exc_info=True)
