"""V7 S2: the GitHub backend against a fake HTTP transport and a fake `git`. Real GitHub is
never contacted."""

from __future__ import annotations

import base64
from typing import Any

import pytest

from aicorp.config import Settings
from aicorp.repos.github import GitHubBackend
from aicorp.repos.manager import RepoDenied

TOKEN = "ghp_" + "Qx7" * 12
SHA_MAIN, SHA_HEAD = "a" * 40, "b" * 40


class FakeGitHub:
    def __init__(self, fail_push: bool = False) -> None:
        self.calls: list[tuple[str, str, dict[str, str], Any]] = []
        self.git_calls: list[tuple[list[str], dict[str, str]]] = []
        self.fail_push = fail_push
        self.merged_with: Any = None

    def transport(self, method: str, url: str, headers: dict[str, str], body: Any) -> tuple[int, Any]:
        self.calls.append((method, url, headers, body))
        path = url.split("https://api.test", 1)[1]
        if method == "POST" and path == "/orgs/acme/repos":
            return 201, {"name": body["name"], "private": body["private"],
                         "default_branch": "main"}
        if method == "GET" and "/git/commits/" in path:
            return 200, {"tree": {"sha": "7" * 40}}
        if method == "GET" and path.endswith("/git/ref/heads/main"):
            return 200, {"object": {"sha": SHA_MAIN}}
        if method == "GET" and "/git/ref/heads/" in path:
            return 200, {"object": {"sha": SHA_HEAD}}
        if method == "POST" and path.endswith("/git/refs"):
            return 201, {}
        if method == "POST" and path.endswith("/pulls"):
            return 201, {"number": 7, "title": body["title"], "body": body["body"],
                         "head": {"ref": body["head"], "sha": SHA_HEAD}, "state": "open",
                         "html_url": "https://github.com/acme/p/pull/7"}
        if method == "GET" and path.endswith("/pulls/7"):
            return 200, {"number": 7, "title": "t", "head": {"ref": "feature/x", "sha": SHA_HEAD},
                         "state": "open", "merged": False}
        if method == "PUT" and path.endswith("/pulls/7/merge"):
            self.merged_with = body
            return 200, {"sha": "c" * 40, "merged": True}
        if method == "DELETE" and path == "/installation/token":
            return 204, None
        return 404, {"message": f"Not Found {TOKEN}"}  # a hostile error text with the token

    def git(self, argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
        self.git_calls.append((argv, env))
        if self.fail_push:
            return 1, "", f"fatal: auth failed for https://x-access-token:{TOKEN}@github.com/acme/p.git"
        return 0, "", ""


@pytest.fixture
def gh(settings: Settings) -> tuple[GitHubBackend, FakeGitHub]:
    s = settings.model_copy(update={"repo_backend": "github", "github_org": "acme",
                                    "github_api_url": "https://api.test", "github_token": TOKEN})
    fake = FakeGitHub()
    return GitHubBackend(s, transport=fake.transport, git_runner=fake.git,
                         git_host="https://github.com"), fake


def test_api_flow(gh: tuple[GitHubBackend, FakeGitHub]) -> None:
    b, fake = gh
    info = b.create_repo("p", private=True)
    assert info.url == "https://github.com/acme/p.git" and info.private
    assert fake.calls[0][3] == {"name": "p", "private": True, "auto_init": True}
    assert b.create_branch("p", "feature/x") == SHA_MAIN
    assert fake.calls[-1][3] == {"ref": "refs/heads/feature/x", "sha": SHA_MAIN}
    pr = b.open_pr("p", "feature/x", "T", "B")
    assert pr.number == 7 and pr.head_sha == SHA_HEAD and pr.branch == "feature/x"
    assert b.get_pr("p", 7).state == "open"
    assert b.merge_pr("p", 7) == "c" * 40
    assert fake.merged_with["sha"] == SHA_HEAD  # the merge is pinned to the head just read
    assert all(c[2]["Authorization"] == f"Bearer {TOKEN}" for c in fake.calls)


def test_push_passes_the_token_only_through_the_environment(gh: tuple[GitHubBackend, FakeGitHub],
                                                            tmp_path: Any) -> None:
    b, fake = gh
    assert b.push("p", "feature/x", str(tmp_path / "gitdir")) == SHA_HEAD
    argv, env = fake.git_calls[0]
    assert TOKEN not in " ".join(argv)  # never in argv
    assert "push" in argv and "refs/heads/feature/x:refs/heads/feature/x" in argv
    assert argv[argv.index("push") + 2] == "https://github.com/acme/p.git"  # no credentials in the URL
    assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader"
    basic = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert env["GIT_CONFIG_VALUE_0"] == f"Authorization: Basic {basic}"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert not any(k in env for k in ("GITHUB_TOKEN", "AICORP_GITHUB_TOKEN"))


def test_errors_are_scrubbed(settings: Settings, tmp_path: Any) -> None:
    s = settings.model_copy(update={"repo_backend": "github", "github_org": "acme",
                                    "github_api_url": "https://api.test", "github_token": TOKEN})
    fake = FakeGitHub(fail_push=True)
    b = GitHubBackend(s, transport=fake.transport, git_runner=fake.git)
    with pytest.raises(RepoDenied) as e:
        b.push("p", "feature/x", str(tmp_path / "g"))
    assert TOKEN not in str(e.value) and "git push failed" in str(e.value)
    with pytest.raises(RepoDenied) as e2:
        b.get_pr("p", 99)  # 404 whose message contains the token
    assert TOKEN not in str(e2.value) and "404" in str(e2.value)

    def boom(*a: Any) -> Any:
        raise OSError(f"connection to https://x:{TOKEN}@h failed")

    b2 = GitHubBackend(s, transport=boom)
    with pytest.raises(RepoDenied) as e3:
        b2.create_repo("p", private=True)
    assert TOKEN not in str(e3.value) and TOKEN not in repr(e3.value.__cause__)


def test_revoke_clears_the_token_and_stops_use(gh: tuple[GitHubBackend, FakeGitHub]) -> None:
    b, fake = gh
    b.revoke()
    assert b._token is None
    assert not fake.calls  # a PAT is not revoked remotely
    with pytest.raises(RepoDenied, match="revoked"):
        b.create_repo("p", private=True)


def test_app_installation_token_is_revoked_remotely_and_failures_are_ignored(settings: Settings) -> None:
    s = settings.model_copy(update={"github_org": "acme", "github_api_url": "https://api.test"})
    fake = FakeGitHub()
    b = GitHubBackend(s, token="ghs_" + "A" * 36, transport=fake.transport, git_runner=fake.git)
    b.revoke()
    assert fake.calls[0][0] == "DELETE" and fake.calls[0][1].endswith("/installation/token")

    def boom(*a: Any) -> Any:
        raise OSError("down")

    GitHubBackend(s, token="ghs_" + "B" * 36, transport=boom).revoke()  # does not raise


def test_non_https_is_refused(settings: Settings) -> None:
    from aicorp.repos.github import urllib_transport

    with pytest.raises(RepoDenied):
        urllib_transport("GET", "http://example.invalid/x", {}, None)


def test_manager_over_the_github_backend_with_fakes(settings: Settings) -> None:
    """The policy layer drives the github backend end to end (fake HTTP, fake git)."""
    from aicorp.models.events import EventType
    from aicorp.repos.manager import RepoManager
    from tests.fakes import InMemoryStore
    from tests.test_repo_v7 import emit_verdict  # noqa: F401  (shared helper import check)

    s = settings.model_copy(update={"repo_backend": "github", "github_org": "acme",
                                    "github_api_url": "https://api.test", "github_token": TOKEN,
                                    "sandbox": "docker"})
    fake = FakeGitHub()
    backend = GitHubBackend(s, transport=fake.transport, git_runner=fake.git)
    store = InMemoryStore()
    from aicorp.models.run import Run

    rid = store.create_run(Run(goal="g", company_budget_usd=1.0)).id
    mgr = RepoManager(s, store, backend)

    class A:
        def __init__(self, id: str, role: str) -> None:
            self.id, self.role, self.name = id, role, role

    ceo, builder = A("c", "ceo"), A("b", "builder")
    mgr.create_repo(rid, ceo, "P", True)
    mgr.create_branch(rid, builder, "", "feature/x")
    pr = backend.open_pr("p", "feature/x", "t", "b")  # PR 7 on the fake
    store.events.emit(rid, EventType.REPO_PR_OPENED, "b",
                      payload={"repo": "p", "pr": pr.number, "branch": "feature/x"})
    store.events.emit(rid, EventType.TEST_VERDICT, "t", payload={"passed": True, "tree": "7" * 40})
    assert mgr.merge_pr(rid, ceo, "", 7) == "c" * 40
    assert fake.merged_with["sha"] == SHA_HEAD
    store.events.emit(rid, EventType.TEST_VERDICT, "t", payload={"passed": True, "tree": "8" * 40})
    mgr.revoke_run(rid, "kill")
    assert TOKEN not in str([e.payload for e in store.events.query(rid)])
