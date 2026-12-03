"""RepoManager: the host-side owner of every repo operation (V7 S2). FROZEN interface (Phase 0).

`services.repos` is built by build_services. The repo tools (tools/repo_tools.py) call it;
nothing else touches a repo or the token.

Separation (docs/sandbox-and-github.md "How the two modules connect"): code runs only inside
the sandbox. Only commits leave it, through these methods, which run on the HOST with a token
the agent never sees. The token comes from settings.github_token (AICORP_GITHUB_TOKEN); it is
passed to git/HTTP only for the one call (never in a sandbox environment, a command line that
is logged, an event payload, a prompt or a log line) and is redacted from every error text.

Backends (settings.repo_backend):
- "off"    every method raises RepoDisabled.
- "local"  bare repos under <home>/repos/<name>.git plus a JSON pull-request table: the dev
           and test backend, no network, behaves like the real one.
- "github" the GitHub REST API (settings.github_api_url, settings.github_org) for repos,
           PRs and merges, and `git push` over HTTPS from the host workspace git dir.

State is derived from events (event-first): repo.created, repo.branch_created, repo.pushed,
repo.pr_opened, repo.merged, repo.denied, repo.token_revoked. A run's project repo is the
last repo.created on that run.
"""

from __future__ import annotations

import re
import threading
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel, Field

from aicorp.errors import AicorpError
from aicorp.models.events import EventType
from aicorp.models.org import utcnow
from aicorp.redact import find_secrets, redact

if TYPE_CHECKING:
    from aicorp.config import Settings


class RepoDisabled(AicorpError):
    """settings.repo_backend is "off"."""


class RepoDenied(AicorpError):
    """A repo operation was refused (limits, no tester approval, wrong role, no repo...).
    The tool layer turns it into repo.denied + tool.denied."""


class RepoInfo(BaseModel):
    name: str
    url: str  # clone URL WITHOUT credentials
    private: bool = True
    default_branch: str = "main"


class PullRequest(BaseModel):
    number: int
    branch: str
    title: str
    head_sha: str  # the branch tip when the PR was opened or last pushed
    state: str = "open"  # open | merged | closed
    url: str = ""
    body: str = Field(default="", max_length=4000)


class RepoBackend(Protocol):
    """One implementation per settings.repo_backend value. All methods run on the host."""

    def create_repo(self, name: str, *, private: bool) -> RepoInfo: ...

    def create_branch(self, repo: str, branch: str, *, from_branch: str = "main") -> str:
        """Returns the branch tip sha."""
        ...

    def push(self, repo: str, branch: str, workdir: str) -> str:
        """Push `branch` of the git dir at `workdir` (the host workspace repo) to the remote.
        Returns the pushed tip sha."""
        ...

    def open_pr(self, repo: str, branch: str, title: str, body: str) -> PullRequest: ...

    def get_pr(self, repo: str, number: int) -> PullRequest: ...

    def tree_of(self, repo: str, sha: str) -> str:
        """The git tree hash of commit `sha` in the remote repo."""
        ...

    def merge_pr(self, repo: str, number: int, expected_sha: str | None = None) -> str:
        """Merge; refused if the PR head is no longer `expected_sha`. Returns the merge sha."""
        ...

    def revoke(self) -> None:
        """Drop the token from memory and, where the platform allows it, revoke it."""
        ...




_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
_PROTECTED = frozenset({"main", "master", "head"})
_MAX_MESSAGE, _MAX_TITLE, _MAX_BODY = 500, 200, 4000
_WRITE_ROLES = ("builder", "fixer")


def valid_branch(branch: str) -> str | None:
    """None if `branch` is an acceptable feature branch name, else the reason."""
    if not isinstance(branch, str) or not _BRANCH_RE.match(branch):
        return "branch names use letters, digits, '.', '_', '-' and '/' only (max 100)"
    parts = branch.split("/")
    if ".." in branch or "//" in branch or branch.endswith(("/", ".", ".lock")):
        return "odd branch name (no '..', '//', trailing '/', '.' or '.lock')"
    if any(p.startswith(".") or p.lower().endswith(".lock") or p == "" for p in parts):
        return "odd branch name (no path segment may start with '.')"
    if branch.lower() in _PROTECTED or parts[0].lower() in ("refs", "head"):
        return "main is protected: nobody pushes to it directly; use a feature branch and a PR"
    return None


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60].strip("-")


class RepoManager:
    """Policy around a RepoBackend: roles, limits, tester approval, events (V7 S2)."""

    def __init__(self, settings: Settings, store: Any, backend: RepoBackend | None = None) -> None:
        self.settings = settings
        self.store = store
        self.backend = backend
        self._lock = threading.RLock()

    @property
    def enabled(self) -> bool:
        return repos_enabled(self.settings)

    def connected_mode(self) -> bool:
        """True when the repos come from the owner's connected GitHub account (Connect →
        GitHub), not from the AICORP_REPO_BACKEND environment configuration."""
        return env_backend(self.settings) is None and repos_enabled(self.settings)

    # -- internals --

    def _backend(self) -> RepoBackend:
        if not self.enabled:
            raise RepoDisabled("the repo module is switched off (repo_backend=off)")
        if self.connected_mode():
            # Built per call from the live connection, so a disconnect takes effect at once.
            from aicorp import github_account
            from aicorp.repos.github import GitHubBackend

            try:
                conn = github_account.connection(self.settings.home)
            except Exception as exc:  # noqa: BLE001
                raise RepoDenied(f"the GitHub connection is not usable: {redact(str(exc))[:200]}") from None
            if conn is None:
                raise RepoDisabled("GitHub is not connected")
            if self.backend is not None and not isinstance(self.backend, GitHubBackend):
                return self.backend  # tests inject a fake backend
            tok, owner, kind = conn
            return GitHubBackend(self.settings, token=tok, owner=owner, owner_kind=kind)
        if self.backend is None:
            if self.settings.repo_backend == "local":
                from aicorp.repos.local import LocalBackend

                self.backend = LocalBackend(self.settings)
            elif self.settings.repo_backend == "github":
                from aicorp.repos.github import GitHubBackend

                self.backend = GitHubBackend(self.settings)
            else:
                raise RepoDisabled(f"unknown repo_backend {self.settings.repo_backend!r}")
        return self.backend

    def _events(self, run_id: str, *types: EventType) -> list[Any]:
        return self.store.events.query(run_id, types=list(types))

    def _emit(self, run_id: str, type: EventType, actor_id: str, payload: dict[str, Any]) -> None:
        safe = {k: (redact(v) if isinstance(v, str) else v) for k, v in payload.items()}
        self.store.events.emit(run_id, type, actor_id, payload=safe)

    def _deny(self, run_id: str, agent: Any, tool: str, reason: str, **extra: Any) -> Any:
        self._emit(run_id, EventType.REPO_DENIED, getattr(agent, "id", "system"),
                   {"tool": tool, "reason": reason, "role": getattr(agent, "role", ""), **extra})
        exc = RepoDenied(redact(reason))
        exc.emitted = True  # type: ignore[attr-defined]
        raise exc

    def _agent_code_on_host(self) -> bool:
        kind = self.settings.sandbox
        if kind == "auto":
            from aicorp.workspace import sandbox as _sb

            return not _sb.docker_available()
        return kind != "docker"

    def _revoked(self, run_id: str) -> bool:
        return bool(self._events(run_id, EventType.REPO_TOKEN_REVOKED))

    def _project_repo(self, run_id: str) -> str | None:
        created = self._events(run_id, EventType.REPO_CREATED)
        return created[-1].payload.get("repo") if created else None

    def _gate(self, run_id: str, agent: Any, tool: str, roles: tuple[str, ...]) -> None:
        self._backend()  # RepoDisabled when off
        if self._revoked(run_id):
            self._deny(run_id, agent, tool, "the repo token was revoked for this run")
        try:
            killed = bool(self.store.is_killed(run_id))
        except Exception:  # noqa: BLE001 - unknown run state fails closed below
            killed = True
        if killed:  # a kill from another process counts before end_run has run
            self._deny(run_id, agent, tool, "the run was killed; the repo token is unusable")
        if self.settings.repo_backend == "github" and self._agent_code_on_host():
            self._deny(run_id, agent, tool,
                       "agent code on the host could read the GitHub token; use Docker "
                       "(sandbox=docker) with the github backend")
        if getattr(agent, "role", None) not in roles:
            self._deny(run_id, agent, tool,
                       f"the {getattr(agent, 'role', '?')} role may not use {tool} "
                       f"(allowed: {', '.join(roles)})")

    def _repo_for(self, run_id: str, agent: Any, tool: str, repo: str) -> str:
        project = self._project_repo(run_id)
        if project is None:
            self._deny(run_id, agent, tool, "this run has no repo yet (the CEO calls repo_create)")
        if repo and repo != project:
            self._deny(run_id, agent, tool, f"{repo!r} is not this run's project repo")
        return str(project)

    def _check_branch(self, run_id: str, agent: Any, tool: str, branch: str) -> None:
        if (why := valid_branch(branch)) is not None:
            self._deny(run_id, agent, tool, f"invalid branch {branch!r}: {why}")

    def _created_branch(self, run_id: str, repo: str, branch: str) -> bool:
        return any(e.payload.get("repo") == repo and e.payload.get("branch") == branch
                   for e in self._events(run_id, EventType.REPO_BRANCH_CREATED))

    def _clean(self, run_id: str, agent: Any, tool: str, what: str, text: str, limit: int,
               *, required: bool = True) -> str:
        """Untrusted agent text: no NULs, no secret (defence in depth beside the policy
        layer), redacted, length-capped."""
        text = (text or "").replace("\x00", "").strip()
        if required and not text:
            self._deny(run_id, agent, tool, f"{what} must not be empty")
        if find_secrets(text):
            self._deny(run_id, agent, tool, f"refused: the {what} contains a secret")
        return redact(text)[:limit]

    # -- called by the repo tools (agent = the AgentSpec of the caller) --

    def create_repo(self, run_id: str, agent: Any, project_name: str, private: bool) -> RepoInfo:
        with self._lock:
            self._gate(run_id, agent, "repo_create", ("ceo",))
            if self._project_repo(run_id) is not None:
                self._deny(run_id, agent, "repo_create",
                           "this run already has a project repo (one repo per project)")
            base = _slug(project_name or "")
            if not base:
                self._deny(run_id, agent, "repo_create", "the project name is not usable")
            backend = self._backend()
            info: RepoInfo | None = None
            for name in (base, f"{base}-{run_id[-6:].lower()}"):
                try:
                    info = backend.create_repo(name, private=private)
                    break
                except RepoDenied as e:
                    if "exist" not in str(e).lower() and "422" not in str(e):
                        self._deny(run_id, agent, "repo_create", str(e))
            if info is None:
                self._deny(run_id, agent, "repo_create", f"could not create a repo named {base!r}")
            assert info is not None
            self._emit(run_id, EventType.REPO_CREATED, agent.id,
                       {"repo": info.name, "url": info.url, "private": info.private})
            return info

    def create_branch(self, run_id: str, agent: Any, repo: str, branch: str) -> str:
        with self._lock:
            self._gate(run_id, agent, "repo_branch", _WRITE_ROLES)
            repo = self._repo_for(run_id, agent, "repo_branch", repo)
            self._check_branch(run_id, agent, "repo_branch", branch)
            if self._created_branch(run_id, repo, branch):
                self._deny(run_id, agent, "repo_branch", f"branch {branch!r} already exists")
            try:
                sha = self._backend().create_branch(repo, branch)
            except RepoDenied as e:
                self._deny(run_id, agent, "repo_branch", str(e))
            self._emit(run_id, EventType.REPO_BRANCH_CREATED, agent.id,
                       {"repo": repo, "branch": branch, "sha": sha})
            return sha

    def commit_push(self, run_id: str, agent: Any, repo: str, branch: str, message: str,
                    workdir: str) -> str:
        from aicorp.workspace.manager import Workspace

        with self._lock:
            tool = "repo_commit_push"
            self._gate(run_id, agent, tool, _WRITE_ROLES)
            repo = self._repo_for(run_id, agent, tool, repo)
            self._check_branch(run_id, agent, tool, branch)
            if not self._created_branch(run_id, repo, branch):
                self._deny(run_id, agent, tool,
                           f"branch {branch!r} does not exist; call repo_branch first")
            message = self._clean(run_id, agent, tool, "commit message", message, _MAX_MESSAGE)
            pushed = self._events(run_id, EventType.REPO_PUSHED)
            if len(pushed) >= self.settings.repo_max_commits_per_run:
                self._deny(run_id, agent, tool,
                           f"commit limit reached for this run "
                           f"({self.settings.repo_max_commits_per_run})",
                           limit="repo_max_commits_per_run")
            cutoff = utcnow() - timedelta(hours=1)
            recent = [e for e in pushed if e.ts >= cutoff]
            if len(recent) >= self.settings.repo_max_pushes_per_hour:
                self._deny(run_id, agent, tool,
                           f"push limit reached ({self.settings.repo_max_pushes_per_hour} per hour)",
                           limit="repo_max_pushes_per_hour")
            backend = self._backend()
            ws = Workspace(run_id, Path(workdir), Path(self.settings.home) / "git" / run_id)
            try:
                if ws.branch_sha(branch) is None:
                    fetch = getattr(backend, "fetch_base", None)
                    base = fetch(repo, str(ws.git_dir), branch) if callable(fetch) else None
                    ws.switch_branch(branch, base_sha=base)
                else:
                    ws.switch_branch(branch)
                tree = ws.tree_sha()  # the same computation the tester uses
                leaks = []
                for path, text in ws.tree_blobs(tree):
                    kinds = find_secrets(text)
                    if kinds:
                        leaks.append((path, kinds))
                if leaks:
                    self._deny(run_id, agent, tool,
                               "refused: secret-looking content in "
                               + ", ".join(f"{p} ({'/'.join(k)})" for p, k in leaks[:10])
                               + "; remove it before pushing",
                               files=[p for p, _ in leaks[:10]])
                ws.commit_tree(tree, message, author=agent.name)
                tip = ws.branch_sha(branch)
                if tip is None:
                    self._deny(run_id, agent, tool, "nothing to commit")
                last = [e for e in pushed if e.payload.get("branch") == branch]
                if last and last[-1].payload.get("sha") == tip:
                    return f"nothing new to commit on {branch}; tip is {str(tip)[:12]}"
                sha = backend.push(repo, branch, str(ws.git_dir)) or str(tip)
            except RepoDenied as e:
                if getattr(e, "emitted", False):
                    raise
                self._deny(run_id, agent, tool, str(e))
            except RepoDisabled:
                raise
            except Exception as e:  # noqa: BLE001
                self._deny(run_id, agent, tool,
                           f"commit or push failed: {type(e).__name__}: {redact(str(e))[:200]}")
            self._emit(run_id, EventType.REPO_PUSHED, agent.id, {
                "repo": repo, "branch": branch, "sha": sha, "commits_in_run": len(pushed) + 1,
                "pushes_last_hour": len(recent) + 1})
            return sha

    def open_pr(self, run_id: str, agent: Any, repo: str, branch: str, title: str,
                body: str) -> PullRequest:
        with self._lock:
            tool = "repo_open_pr"
            self._gate(run_id, agent, tool, _WRITE_ROLES)
            repo = self._repo_for(run_id, agent, tool, repo)
            self._check_branch(run_id, agent, tool, branch)
            if not any(e.payload.get("branch") == branch and e.payload.get("repo") == repo
                       for e in self._events(run_id, EventType.REPO_PUSHED)):
                self._deny(run_id, agent, tool,
                           f"branch {branch!r} has no pushed commits; call repo_commit_push first")
            title = self._clean(run_id, agent, tool, "title", title, _MAX_TITLE)
            body = self._clean(run_id, agent, tool, "body", body, _MAX_BODY, required=False)
            try:
                pr = self._backend().open_pr(repo, branch, title, body)
            except RepoDenied as e:
                self._deny(run_id, agent, tool, str(e))
            self._emit(run_id, EventType.REPO_PR_OPENED, agent.id, {
                "repo": repo, "pr": pr.number, "branch": branch, "head_sha": pr.head_sha,
                "title": title, "url": pr.url})
            return pr

    def merge_pr(self, run_id: str, agent: Any, repo: str, number: int) -> str:
        """Refused unless the latest test.verdict of the run passed AND its commit is the
        PR head (the independent tester approved exactly what is being merged)."""
        with self._lock:
            tool = "repo_merge"
            self._gate(run_id, agent, tool, ("ceo",))
            repo = self._repo_for(run_id, agent, tool, repo)
            if not any(e.payload.get("repo") == repo and e.payload.get("pr") == number
                       for e in self._events(run_id, EventType.REPO_PR_OPENED)):
                self._deny(run_id, agent, tool,
                           f"pull request #{number} was not opened in this run")
            backend = self._backend()
            try:
                pr = backend.get_pr(repo, number)  # fresh: the branch tip may have moved
            except RepoDenied as e:
                self._deny(run_id, agent, tool, str(e))
            if pr.state != "open":
                self._deny(run_id, agent, tool, f"pull request #{number} is {pr.state}")
            verdicts = self._events(run_id, EventType.TEST_VERDICT)
            v = verdicts[-1].payload if verdicts else {}
            stale = "tester approval missing/stale"
            if not verdicts:
                self._deny(run_id, agent, tool, stale, pr=number, detail="no test.verdict yet")
            if v.get("passed") is not True:
                self._deny(run_id, agent, tool, stale, pr=number,
                           detail="the latest test verdict did not pass")
            # the verdict is bound to CONTENT: the git tree the tester tested must be the tree
            # of the PR head (commit ids differ across auto-commits and do not matter)
            try:
                head_tree = backend.tree_of(repo, pr.head_sha)
            except RepoDenied as e:
                self._deny(run_id, agent, tool, str(e))
            if not v.get("tree") or v.get("tree") != head_tree:
                self._deny(run_id, agent, tool, stale, pr=number, head_sha=pr.head_sha,
                           detail="the tested work tree is not the PR head's tree")
            try:
                sha = backend.merge_pr(repo, number, pr.head_sha)
            except RepoDenied as e:
                self._deny(run_id, agent, tool, str(e))
            self._emit(run_id, EventType.REPO_MERGED, agent.id, {
                "repo": repo, "pr": number, "branch": pr.branch, "head_sha": pr.head_sha,
                "sha": sha})
            return sha

    # -- called by the runtime --

    def revoke_run(self, run_id: str, reason: str) -> None:
        """Kill switch and run end: revoke the project token, emit repo.token_revoked once.
        Afterwards every repo operation of the run is denied. Idempotent; a backend failure
        never blocks ending a run."""
        if not self.enabled:
            return
        with self._lock:
            if self._revoked(run_id):
                return
            try:
                if self.backend is not None:
                    self.backend.revoke()
                    # the github backend is rebuilt (with the configured token) for the
                    # next run; THIS run is locked out by the event below
                    if self.settings.repo_backend == "github":
                        self.backend = None
            except Exception:  # noqa: BLE001
                pass
            self._emit(run_id, EventType.REPO_TOKEN_REVOKED, "system", {
                "repo": self._project_repo(run_id), "reason": reason,
                "backend": self.settings.repo_backend})


def build_repo_manager(settings: Settings, store: Any) -> RepoManager:
    """The manager for settings (a backend only when repo_backend is not "off")."""
    return RepoManager(settings, store)


def env_backend(settings: Any) -> str | None:
    """The backend set by AICORP_REPO_BACKEND ("local" | "github"), or None when off."""
    v = getattr(settings, "repo_backend", "off")
    return None if v in ("off", "", None) else str(v)


def repos_enabled(settings: Any) -> bool:
    """Project repos are on: configured by environment, or GitHub connected in the UI."""
    if env_backend(settings) is not None:
        return True
    home = getattr(settings, "home", None)
    if home is None:
        return False
    from aicorp import github_account

    try:
        return github_account.ready(home) is not None
    except Exception:  # noqa: BLE001
        return False
