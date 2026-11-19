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


def _todo(ctx: ToolContext, args: BaseModel) -> str:  # replaced by S2
    raise ToolDenied("the repo tools are not available yet")


REPO_CREATE = ToolSpec(
    "repo_create", "Create the project's repository (once per project).", RepoCreateArgs, _todo)
REPO_BRANCH = ToolSpec(
    "repo_branch", "Create a feature branch in the project repo.", RepoBranchArgs, _todo)
REPO_COMMIT_PUSH = ToolSpec(
    "repo_commit_push", "Commit the workspace changes to your branch and push them.",
    RepoCommitPushArgs, _todo)
REPO_OPEN_PR = ToolSpec(
    "repo_open_pr", "Open a pull request for your branch.", RepoOpenPrArgs, _todo)
REPO_MERGE = ToolSpec(
    "repo_merge", "Merge a pull request. Refused unless the independent tester passed the "
    "PR's head commit.", RepoMergeArgs, _todo)
