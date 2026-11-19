"""Repo tools (V7 S2, docs/sandbox-and-github.md). FROZEN names and arguments (Phase 0);
stream S2 implements the handlers on top of aicorp.repos.

repo_create(project_name, private)            CEO only. One repo per project.
repo_branch(repo, branch)                     builder / fixer: a feature branch
repo_commit_push(repo, branch, message)       builder / fixer: commit the workspace, push
repo_open_pr(repo, branch, title, body)       builder / fixer
repo_merge(repo, pr)                          CEO; ONLY after a passing tester verdict whose
                                              commit is the PR head

Rules the handlers enforce (every refusal emits repo.denied and raises ToolDenied):
- the token never reaches an agent, a sandbox, a prompt, an event or a log;
- limits: settings.repo_max_commits_per_run and settings.repo_max_pushes_per_hour;
- a killed or ended run can do nothing (the registry's gate already stops killed runs).
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from aicorp.errors import ToolDenied
from aicorp.models.events import EventType
from aicorp.redact import redact
from aicorp.repos.manager import RepoDenied, RepoDisabled
from aicorp.tools.base import ToolContext, ToolSpec


class RepoCreateArgs(BaseModel):
    project_name: str = Field(description="Short project name, e.g. url-shortener.")
    private: bool = True


class RepoBranchArgs(BaseModel):
    repo: str = Field(default="", description="Repo name (empty = the project repo).")
    branch: str = Field(description="Feature branch name, e.g. feature/add-cli.")


class RepoCommitPushArgs(BaseModel):
    repo: str = ""
    branch: str
    message: str = Field(description="Commit message.")


class RepoOpenPrArgs(BaseModel):
    repo: str = ""
    branch: str
    title: str
    body: str = ""


class RepoMergeArgs(BaseModel):
    repo: str = ""
    pr: int = Field(description="Pull request number.")


def _repos(ctx: ToolContext):  # noqa: ANN202
    repos = getattr(ctx.services, "repos", None)
    if repos is None or not repos.enabled:
        raise ToolDenied("the repo tools are switched off (repo_backend=off)")
    return repos


def _guard(fn):  # noqa: ANN001, ANN202
    """RepoDenied / RepoDisabled become ToolDenied (the registry emits tool.denied; the
    manager already emitted repo.denied). Messages are redacted: no token ever surfaces."""
    def run(ctx: ToolContext, args: BaseModel) -> str:
        try:
            return redact(fn(ctx, args, _repos(ctx)))
        except (RepoDenied, RepoDisabled) as e:
            raise ToolDenied(redact(str(e))) from None
    return run


@_guard
def _repo_create(ctx: ToolContext, args: RepoCreateArgs, repos) -> str:  # noqa: ANN001
    info = repos.create_repo(ctx.run_id, ctx.agent, args.project_name, args.private)
    return (f"created repo {info.name} ({'private' if info.private else 'public'}), "
            f"default branch {info.default_branch}")


@_guard
def _repo_branch(ctx: ToolContext, args: RepoBranchArgs, repos) -> str:  # noqa: ANN001
    sha = repos.create_branch(ctx.run_id, ctx.agent, args.repo, args.branch)
    return f"created branch {args.branch} at {sha[:12]}"


@_guard
def _repo_commit_push(ctx: ToolContext, args: RepoCommitPushArgs, repos) -> str:  # noqa: ANN001
    ws = ctx.services.workspaces.get(ctx.run_id)
    sha = repos.commit_push(ctx.run_id, ctx.agent, args.repo, args.branch, args.message,
                            str(ws.root))
    n = len(repos.store.events.query(ctx.run_id, types=[EventType.REPO_PUSHED]))
    return (f"pushed {args.branch} at {sha[:12]} (commits this run: {n}/"
            f"{repos.settings.repo_max_commits_per_run})")


@_guard
def _repo_open_pr(ctx: ToolContext, args: RepoOpenPrArgs, repos) -> str:  # noqa: ANN001
    pr = repos.open_pr(ctx.run_id, ctx.agent, args.repo, args.branch, args.title, args.body)
    return f"opened PR #{pr.number} for {pr.branch} (head {pr.head_sha[:12]})"


@_guard
def _repo_merge(ctx: ToolContext, args: RepoMergeArgs, repos) -> str:  # noqa: ANN001
    sha = repos.merge_pr(ctx.run_id, ctx.agent, args.repo, args.pr)
    return f"merged PR #{args.pr} into main ({sha[:12]})"


REPO_CREATE = ToolSpec(
    "repo_create", "Create the project's repository (once per project).", RepoCreateArgs, _repo_create)
REPO_BRANCH = ToolSpec(
    "repo_branch", "Create a feature branch in the project repo.", RepoBranchArgs, _repo_branch)
REPO_COMMIT_PUSH = ToolSpec(
    "repo_commit_push", "Commit the workspace changes to your branch and push them.",
    RepoCommitPushArgs, _repo_commit_push)
REPO_OPEN_PR = ToolSpec(
    "repo_open_pr", "Open a pull request for your branch.", RepoOpenPrArgs, _repo_open_pr)
REPO_MERGE = ToolSpec(
    "repo_merge", "Merge a pull request. Refused unless the independent tester passed the "
    "PR's head commit.", RepoMergeArgs, _repo_merge)
