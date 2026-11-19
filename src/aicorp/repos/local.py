"""The "local" repo backend (V7 S2): bare repos under <home>/repos/<name>.git plus a JSON
pull-request table. It behaves like GitHub (a repo starts with `main`, branches, PRs, merges
of the PR's current branch tip) with NO network. Used for every automated test and for dev.

All git calls run on the host with the hardened environment of workspace/manager.py (no
system or global config, hooks off, minimal env)."""

from __future__ import annotations

import json
import re
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aicorp.repos.manager import PullRequest, RepoDenied, RepoInfo
from aicorp.workspace.manager import _safe_dir, git_env

if TYPE_CHECKING:
    from aicorp.config import Settings

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_IDENT = {"GIT_AUTHOR_NAME": "aicorp", "GIT_AUTHOR_EMAIL": "aicorp@aicorp.local",
          "GIT_COMMITTER_NAME": "aicorp", "GIT_COMMITTER_EMAIL": "aicorp@aicorp.local"}
_LOCK = threading.RLock()  # one PR table and one set of bare repos per process


class GitError(RuntimeError):
    pass


def run_git(git_dir: Path | str, *args: str, input_text: str | None = None,
            env: dict[str, str] | None = None) -> str:
    """`git --git-dir <git_dir> ...` in the hardened environment; raises GitError."""
    hooks = (_safe_dir() / "hooks").as_posix()
    argv = ["git", "--git-dir", str(git_dir), "-c", f"core.hooksPath={hooks}",
            "-c", "core.fsmonitor=false", "-c", "submodule.recurse=false", *args]
    # bytes in and out: text mode would turn the LF of `mktree` input into CRLF on Windows
    proc = subprocess.run(argv, capture_output=True,
                          input=input_text.encode("utf-8") if input_text is not None else None,
                          env={**git_env(), **_IDENT, **(env or {})}, check=False)
    out = proc.stdout.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace")
        raise GitError(f"git {args[0] if args else ''} failed ({proc.returncode}): "
                       f"{(err.strip() or out.strip())[-300:]}")
    return out


def valid_repo_name(name: str) -> bool:
    return bool(_NAME_RE.match(name)) and ".." not in name and not name.lower().endswith(".git")


class LocalBackend:
    def __init__(self, settings: Settings) -> None:
        self.root = Path(settings.home) / "repos"

    # -- paths and the PR table --
    def _git_dir(self, repo: str) -> Path:
        if not valid_repo_name(repo):
            raise RepoDenied(f"invalid repo name {repo!r}")
        return self.root / f"{repo}.git"

    def _need(self, repo: str) -> Path:
        gd = self._git_dir(repo)
        if not gd.is_dir():
            raise RepoDenied(f"no such repo {repo!r}")
        return gd

    def _load(self, repo: str) -> list[dict[str, Any]]:
        p = self.root / f"{repo}.prs.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else []

    def _save(self, repo: str, rows: list[dict[str, Any]]) -> None:
        (self.root / f"{repo}.prs.json").write_bytes(json.dumps(rows, indent=1).encode("utf-8"))

    @staticmethod
    def _tip(gd: Path, branch: str) -> str | None:
        try:
            return run_git(gd, "rev-parse", "--verify", "-q",
                           f"refs/heads/{branch}^{{commit}}").strip() or None
        except GitError:
            return None

    def _pr(self, repo: str, row: dict[str, Any], head: str | None = None) -> PullRequest:
        return PullRequest(number=row["number"], branch=row["branch"], title=row["title"],
                           head_sha=head or row["head_sha"], state=row["state"],
                           url=f"{self._git_dir(repo).as_uri()}#pr-{row['number']}",
                           body=row["body"][:4000])

    # -- RepoBackend --
    def create_repo(self, name: str, *, private: bool) -> RepoInfo:
        gd = self._git_dir(name)
        with _LOCK:
            if gd.exists():
                raise RepoDenied(f"repo {name!r} already exists")
            self.root.mkdir(parents=True, exist_ok=True)
            run_git(gd, "init", "-q", "--bare")
            run_git(gd, "symbolic-ref", "HEAD", "refs/heads/main")
            blob = run_git(gd, "hash-object", "-w", "--stdin", input_text=f"# {name}\n").strip()
            tree = run_git(gd, "mktree", input_text=f"100644 blob {blob}\tREADME.md\n").strip()
            commit = run_git(gd, "commit-tree", tree, "-m", "Initial commit").strip()
            run_git(gd, "update-ref", "refs/heads/main", commit)
            self._save(name, [])
        return RepoInfo(name=name, url=gd.as_uri(), private=private)

    def create_branch(self, repo: str, branch: str, *, from_branch: str = "main") -> str:
        gd = self._need(repo)
        with _LOCK:
            if self._tip(gd, branch):
                raise RepoDenied(f"branch {branch!r} already exists")
            base = self._tip(gd, from_branch)
            if not base:
                raise RepoDenied(f"base branch {from_branch!r} does not exist")
            run_git(gd, "update-ref", f"refs/heads/{branch}", base)
            return base

    def fetch_base(self, repo: str, workdir: str, branch: str = "main") -> str:
        """Fetch `branch` into the workspace git dir as refs/aicorp/base; returns its sha."""
        gd = self._need(repo)
        sha = self._tip(gd, branch)
        if not sha:
            raise RepoDenied(f"branch {branch!r} does not exist")
        run_git(workdir, "fetch", "-q", "--no-tags", str(gd),
                f"+refs/heads/{branch}:refs/aicorp/base")
        return sha

    def push(self, repo: str, branch: str, workdir: str) -> str:
        gd = self._need(repo)
        with _LOCK:
            run_git(workdir, "push", "-q", str(gd), f"refs/heads/{branch}:refs/heads/{branch}")
            return self._tip(gd, branch) or ""

    def open_pr(self, repo: str, branch: str, title: str, body: str) -> PullRequest:
        gd = self._need(repo)
        with _LOCK:
            head = self._tip(gd, branch)
            if not head:
                raise RepoDenied(f"branch {branch!r} has not been pushed")
            rows = self._load(repo)
            if any(r["branch"] == branch and r["state"] == "open" for r in rows):
                raise RepoDenied(f"branch {branch!r} already has an open pull request")
            row = {"number": len(rows) + 1, "branch": branch, "title": title, "body": body,
                   "state": "open", "head_sha": head, "merge_sha": None}
            rows.append(row)
            self._save(repo, rows)
            return self._pr(repo, row, head)

    def get_pr(self, repo: str, number: int) -> PullRequest:
        gd = self._need(repo)
        with _LOCK:
            row = next((r for r in self._load(repo) if r["number"] == number), None)
            if row is None:
                raise RepoDenied(f"no pull request #{number} in {repo!r}")
            # an open PR follows its branch (like GitHub): a later push moves the head
            head = self._tip(gd, row["branch"]) if row["state"] == "open" else None
            return self._pr(repo, row, head)

    def tree_of(self, repo: str, sha: str) -> str:
        gd = self._need(repo)
        try:
            return run_git(gd, "rev-parse", "--verify", "-q", f"{sha}^{{tree}}").strip()
        except GitError:
            raise RepoDenied(f"unknown commit {sha[:12]!r}") from None

    def merge_pr(self, repo: str, number: int, expected_sha: str | None = None) -> str:
        gd = self._need(repo)
        with _LOCK:
            rows = self._load(repo)
            row = next((r for r in rows if r["number"] == number), None)
            if row is None:
                raise RepoDenied(f"no pull request #{number} in {repo!r}")
            if row["state"] != "open":
                raise RepoDenied(f"pull request #{number} is {row['state']}")
            head, base = self._tip(gd, row["branch"]), self._tip(gd, "main")
            if not head or not base:
                raise RepoDenied("the PR branch or main is missing")
            if expected_sha is not None and head != expected_sha:
                raise RepoDenied("the branch moved after the tester approved it; not merging")
            try:
                run_git(gd, "merge-base", "--is-ancestor", base, head)
                result = head  # fast-forward
            except GitError:
                try:
                    out = run_git(gd, "merge-tree", "--write-tree",
                                  "--allow-unrelated-histories", base, head)
                except GitError as e:
                    raise RepoDenied(f"merge conflict: {e}") from e
                result = run_git(
                    gd, "commit-tree", out.splitlines()[0].strip(), "-p", base, "-p", head,
                    "-m", f"Merge pull request #{number} from {row['branch']}").strip()
            run_git(gd, "update-ref", "refs/heads/main", result, base)
            row["state"], row["merge_sha"] = "merged", result
            self._save(repo, rows)
            return result

    def revoke(self) -> None:
        return None  # no token

    def list_files(self, repo: str, ref: str = "main") -> list[str]:
        """Files at `ref` (used by tests)."""
        gd = self._need(repo)
        return [p for p in run_git(gd, "ls-tree", "-r", "--name-only", ref).splitlines() if p]
