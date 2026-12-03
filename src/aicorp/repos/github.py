"""The "github" repo backend (V7 S2): the GitHub REST API for repos, branches, PRs and merges,
and `git push` over HTTPS from the host workspace git dir.

Token handling (docs/sandbox-and-github.md): the token lives only in this object, on the
host. It reaches GitHub in an Authorization header of the API calls, and reaches `git` ONLY
through the environment of that one subprocess (GIT_CONFIG_COUNT / GIT_CONFIG_KEY_0 /
GIT_CONFIG_VALUE_0 = http.extraHeader), never in argv (process listings, logs), never in a
URL, a sandbox, an event or a prompt. Every error text is scrubbed of the token.

Both the HTTP layer (`transport`) and the git runner (`git_runner`) are injectable so the
tests exercise this backend without any network and without a real `git push`.
"""

from __future__ import annotations

import base64
import json
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from aicorp.redact import MASK, redact
from aicorp.repos.manager import PullRequest, RepoDenied, RepoInfo
from aicorp.workspace.manager import _safe_dir, git_env

if TYPE_CHECKING:
    from aicorp.config import Settings

# transport(method, url, headers, json_body) -> (status, parsed_json_or_None)
Transport = Callable[[str, str, dict[str, str], "dict[str, Any] | None"], "tuple[int, Any]"]
# git_runner(argv, env) -> (returncode, stdout, stderr)
GitRunner = Callable[[list[str], dict[str, str]], "tuple[int, str, str]"]


def urllib_transport(method: str, url: str, headers: dict[str, str],
                     body: dict[str, Any] | None) -> tuple[int, Any]:
    if urlparse(url).scheme != "https":
        raise RepoDenied("refusing a non-https GitHub URL")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    try:
        return status, (json.loads(raw) if raw else None)
    except ValueError:
        return status, None


def subprocess_git(argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
    proc = subprocess.run(argv, capture_output=True, text=True, env=env, check=False,
                          timeout=120)
    return proc.returncode, proc.stdout, proc.stderr


class GitHubBackend:
    def __init__(self, settings: Settings, *, token: str | None = None,
                 transport: Transport | None = None, git_runner: GitRunner | None = None,
                 git_host: str | None = None, owner: str | None = None,
                 owner_kind: str = "org") -> None:
        self._token: str | None = token if token is not None else settings.github_token
        self.org = owner or settings.github_org
        # "org": repos are created under /orgs/{org}; "user": under the token's own account
        self.owner_kind = owner_kind
        self.api = settings.github_api_url.rstrip("/")
        if git_host is None:
            u = urlparse(self.api)
            git_host = ("https://github.com" if u.netloc == "api.github.com"
                        else f"{u.scheme}://{u.netloc}")
        self.git_host = git_host.rstrip("/")
        self._transport = transport or urllib_transport
        self._git = git_runner or subprocess_git

    # -- helpers --
    def _scrub(self, text: str) -> str:
        t = str(text)
        if self._token:
            t = t.replace(self._token, MASK)
            t = t.replace(base64.b64encode(f"x-access-token:{self._token}".encode()).decode(),
                          MASK)
        return redact(t)

    def _need_token(self) -> str:
        if not self._token:
            raise RepoDenied("the repo token is not available (revoked or not configured)")
        if not self.org:
            raise RepoDenied("settings.github_org is not configured")
        return self._token

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None,
              *, ok: tuple[int, ...] = (200, 201, 204)) -> Any:
        token = self._need_token()
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "aicorp-repo",
                   "Content-Type": "application/json"}
        try:
            status, data = self._transport(method, f"{self.api}{path}", headers, body)
        except RepoDenied:
            raise
        except Exception as e:  # noqa: BLE001
            raise RepoDenied(self._scrub(f"GitHub request failed: {type(e).__name__}: {e}")) from None
        if status not in ok:
            msg = data.get("message", "") if isinstance(data, dict) else ""
            raise RepoDenied(self._scrub(f"GitHub {method} {path.split('?')[0]} -> {status}: {msg}"))
        return data

    def _repo_path(self, repo: str) -> str:
        return f"/repos/{self.org}/{repo}"

    def _pr_from(self, d: dict[str, Any]) -> PullRequest:
        state = "merged" if d.get("merged") or d.get("merged_at") else d.get("state", "open")
        return PullRequest(number=int(d["number"]), branch=d["head"]["ref"],
                           title=str(d.get("title", ""))[:200], head_sha=d["head"]["sha"],
                           state=state, url=str(d.get("html_url", "")),
                           body=str(d.get("body") or "")[:4000])

    # -- RepoBackend --
    def create_repo(self, name: str, *, private: bool) -> RepoInfo:
        self._need_token()
        path = "/user/repos" if self.owner_kind == "user" else f"/orgs/{self.org}/repos"
        d = self._call("POST", path, {"name": name, "private": private, "auto_init": True})
        return RepoInfo(name=d["name"], url=f"{self.git_host}/{self.org}/{d['name']}.git",
                        private=bool(d.get("private", private)),
                        default_branch=d.get("default_branch", "main"))

    def create_branch(self, repo: str, branch: str, *, from_branch: str = "main") -> str:
        base = self._call("GET", f"{self._repo_path(repo)}/git/ref/heads/{from_branch}")
        sha = base["object"]["sha"]
        self._call("POST", f"{self._repo_path(repo)}/git/refs",
                   {"ref": f"refs/heads/{branch}", "sha": sha})
        return sha

    def _run_git(self, workdir: str, *args: str) -> tuple[int, str, str]:
        token = self._need_token()
        hooks = (_safe_dir() / "hooks").as_posix()
        argv = ["git", "--git-dir", str(Path(workdir)), "-c", f"core.hooksPath={hooks}",
                "-c", "core.fsmonitor=false", "-c", "credential.helper=", *args]
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env = {**git_env(), "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
               "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"}
        try:
            return self._git(argv, env)
        except Exception as e:  # noqa: BLE001
            raise RepoDenied(self._scrub(f"git failed: {type(e).__name__}: {e}")) from None

    def _url(self, repo: str) -> str:
        return f"{self.git_host}/{self.org}/{repo}.git"  # never carries credentials

    def fetch_base(self, repo: str, workdir: str, branch: str = "main") -> str:
        rc, _, err = self._run_git(workdir, "fetch", "-q", "--no-tags", self._url(repo),
                                   f"+refs/heads/{branch}:refs/aicorp/base")
        if rc != 0:
            raise RepoDenied(self._scrub(f"git fetch failed: {err.strip()[-300:]}"))
        d = self._call("GET", f"{self._repo_path(repo)}/git/ref/heads/{branch}")
        return d["object"]["sha"]

    def push(self, repo: str, branch: str, workdir: str) -> str:
        rc, _, err = self._run_git(workdir, "push", "-q", self._url(repo),
                                   f"refs/heads/{branch}:refs/heads/{branch}")
        if rc != 0:
            raise RepoDenied(self._scrub(f"git push failed: {err.strip()[-300:]}"))
        d = self._call("GET", f"{self._repo_path(repo)}/git/ref/heads/{branch}")
        return d["object"]["sha"]

    def open_pr(self, repo: str, branch: str, title: str, body: str) -> PullRequest:
        d = self._call("POST", f"{self._repo_path(repo)}/pulls",
                       {"title": title, "head": branch, "base": "main", "body": body})
        return self._pr_from(d)

    def get_pr(self, repo: str, number: int) -> PullRequest:
        return self._pr_from(self._call("GET", f"{self._repo_path(repo)}/pulls/{int(number)}"))

    def tree_of(self, repo: str, sha: str) -> str:
        d = self._call("GET", f"{self._repo_path(repo)}/git/commits/{sha}")
        return str(d["tree"]["sha"])

    def merge_pr(self, repo: str, number: int, expected_sha: str | None = None) -> str:
        # pinned to the approved head: GitHub answers 409 if the branch moved, and we refuse
        head = expected_sha or self.get_pr(repo, number).head_sha
        d = self._call("PUT", f"{self._repo_path(repo)}/pulls/{int(number)}/merge",
                       {"sha": head, "merge_method": "merge"})
        return str((d or {}).get("sha", ""))

    def revoke(self) -> None:
        """Drop the token from memory. A GitHub App installation token (ghs_...) is also
        revoked server side; a classic or fine-grained PAT cannot be revoked by itself, so
        after this the backend simply never uses it again. Failures are ignored."""
        token, self._token = self._token, None
        if token and token.startswith("ghs_"):
            try:
                self._transport("DELETE", f"{self.api}/installation/token",
                                {"Authorization": f"Bearer {token}",
                                 "Accept": "application/vnd.github+json",
                                 "User-Agent": "aicorp-repo"}, None)
            except Exception:  # noqa: BLE001
                pass
