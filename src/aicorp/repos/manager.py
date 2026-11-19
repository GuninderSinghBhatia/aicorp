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

from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel, Field

from aicorp.errors import AicorpError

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

    def merge_pr(self, repo: str, number: int) -> str:
        """Merge; returns the merge commit sha."""
        ...

    def revoke(self) -> None:
        """Drop the token from memory and, where the platform allows it, revoke it."""
        ...


class RepoManager:
    """Policy around a RepoBackend: roles, limits, tester approval, events. S2 implements."""

    def __init__(self, settings: Settings, store: Any, backend: RepoBackend | None = None) -> None:
        self.settings = settings
        self.store = store
        self.backend = backend

    @property
    def enabled(self) -> bool:
        return self.settings.repo_backend not in ("off", "", None)

    # -- called by the repo tools (agent = the AgentSpec of the caller) --

    def create_repo(self, run_id: str, agent: Any, project_name: str, private: bool) -> RepoInfo:
        raise NotImplementedError("V7 S2")

    def create_branch(self, run_id: str, agent: Any, repo: str, branch: str) -> str:
        raise NotImplementedError("V7 S2")

    def commit_push(self, run_id: str, agent: Any, repo: str, branch: str, message: str,
                    workdir: str) -> str:
        raise NotImplementedError("V7 S2")

    def open_pr(self, run_id: str, agent: Any, repo: str, branch: str, title: str,
                body: str) -> PullRequest:
        raise NotImplementedError("V7 S2")

    def merge_pr(self, run_id: str, agent: Any, repo: str, number: int) -> str:
        """Refused unless the latest test.verdict of the run passed AND its commit is the
        PR head (the independent tester approved exactly what is being merged)."""
        raise NotImplementedError("V7 S2")

    # -- called by the runtime --

    def revoke_run(self, run_id: str, reason: str) -> None:
        """Kill switch and run end: revoke the project token, emit repo.token_revoked once."""
        return None  # Phase 0 stub: V7 S2 implements


def build_repo_manager(settings: Settings, store: Any) -> RepoManager:
    """The manager for settings (a backend only when repo_backend is not "off")."""
    return RepoManager(settings, store)
