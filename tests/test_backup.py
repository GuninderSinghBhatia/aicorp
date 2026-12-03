"""Project upload to the owner's GitHub (repos/backup.py). GitHub is a fake transport and git
is a fake runner: no network, no real push."""

from __future__ import annotations

import time
from typing import Any

import pytest

from aicorp import github_account as gh
from aicorp.config import Settings
from aicorp.models.events import EventType
from aicorp.models.run import Run
from aicorp.repos import backup as bk
from aicorp.repos.backup import SNAPSHOT_BRANCH, BackupService, repo_name
from tests.fakes import InMemoryStore

TOKEN = "github_pat_" + "B" * 70 + "q9z8"


class FakeGitHub:
    def __init__(self, login: str = "me", orgs: tuple[str, ...] = ("acme",)) -> None:
        self.login = login
        self.orgs = orgs
        self.repos: set[str] = set()
        self.calls: list[tuple[str, str, Any]] = []
        self.fail_create: int | None = None

    def __call__(self, method: str, url: str, headers: dict[str, str], body: Any) -> tuple[int, Any]:
        self.calls.append((method, url, body))
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        if url.endswith("/user") and method == "GET":
            return 200, {"login": self.login}
        if "/orgs/" in url and method == "GET":
            return (200, {}) if url.rsplit("/", 1)[-1] in self.orgs else (404, {"message": "Not Found"})
        if url.endswith("/repos") and method == "POST":
            if self.fail_create:
                return self.fail_create, {"message": "boom"}
            if body["name"] in self.repos:
                return 422, {"message": "name already exists on this account"}
            self.repos.add(body["name"])
            return 201, {"name": body["name"], "private": body["private"], "default_branch": "main"}
        return 404, {"message": "unexpected"}

    def creates(self) -> list[tuple[str, str, Any]]:
        return [c for c in self.calls if c[0] == "POST" and c[1].endswith("/repos")]


class FakeGit:
    def __init__(self, rc: int = 0, err: str = "") -> None:
        self.rc = rc
        self.err = err
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def __call__(self, argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
        self.calls.append((argv, env))
        if "rev-parse" in argv:
            return 0, "abc123\n", ""
        return self.rc, "", self.err

    def pushes(self) -> list[list[str]]:
        return [a for a, _ in self.calls if "push" in a]


def _no_leaks(run_id: str) -> list[tuple[str, list[str]]]:
    return []


@pytest.fixture
def setup(settings: Settings):  # noqa: ANN201
    store = InMemoryStore()
    run = store.create_run(Run(goal="Build a todo app with tests", company_budget_usd=1.0))
    git_dir = settings.home / "git" / run.id
    git_dir.mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
    gh.save_token(settings.home, TOKEN)
    gh.save_config(settings.home, owner="me", enabled=True)
    hub, git = FakeGitHub(), FakeGit()
    svc = BackupService(settings, store, transport=hub, git_runner=git, scan=_no_leaks)
    return svc, store, run, hub, git


def events(store: InMemoryStore, run_id: str, *t: EventType) -> list[Any]:
    return store.events.query(run_id, types=list(t))


def test_repo_name_is_the_project() -> None:
    assert repo_name("Build a todo app with tests", "01M8Y4TTJA") == "build-a-todo-app-with-tests"
    assert repo_name("!!!", "01ABCDEF") == "project-01abcd"
    assert len(repo_name("x" * 200)) <= 60


def test_first_upload_creates_the_project_repo_and_pushes_the_snapshot(setup: Any) -> None:
    svc, store, run, hub, git = setup
    out = svc.backup(run.id, "progress")
    assert out and out["ok"]
    (create,) = hub.creates()
    assert create[1].endswith("/user/repos"), "the owner is the signed-in account"
    assert create[2]["private"] is True and create[2]["name"] == "build-a-todo-app-with-tests"
    (created,) = events(store, run.id, EventType.REPO_CREATED)
    assert created.payload["repo"] == "build-a-todo-app-with-tests", "the agents' tools see it"
    (push,) = git.pushes()
    assert f"+HEAD:refs/heads/{SNAPSHOT_BRANCH}" in push and not any("main" in a for a in push)
    assert push[push.index("--git-dir") + 1] == str(svc.settings.home / "git" / run.id)
    assert "https://github.com/me/build-a-todo-app-with-tests.git" in push
    (evt,) = events(store, run.id, EventType.BACKUP_PUSHED)
    assert evt.payload["url"] == "https://github.com/me/build-a-todo-app-with-tests"


def test_run_end_also_updates_main_unless_a_pr_was_merged(setup: Any) -> None:
    svc, store, run, hub, git = setup
    svc.backup(run.id, "run end")
    assert "+HEAD:refs/heads/main" in git.pushes()[-1]
    store.events.emit(run.id, EventType.REPO_MERGED, "ceo", payload={"repo": "x", "pr": 1})
    svc.backup(run.id, "run end")
    assert "+HEAD:refs/heads/main" not in git.pushes()[-1], "main holds the reviewed work"
    assert len(hub.creates()) == 1, "one repo per project"


def test_an_existing_agent_repo_is_used(setup: Any) -> None:
    svc, store, run, hub, git = setup
    store.events.emit(run.id, EventType.REPO_CREATED, "ceo", payload={"repo": "todo", "url": "u", "private": True})
    svc.backup(run.id, "progress")
    assert not hub.creates()
    assert "https://github.com/me/todo.git" in git.pushes()[0]


def test_taken_name_gets_the_run_suffix(setup: Any) -> None:
    svc, store, run, hub, _ = setup
    hub.repos.add("build-a-todo-app-with-tests")
    out = svc.backup(run.id, "progress")
    assert out["ok"] and out["repo"] == f"build-a-todo-app-with-tests-{run.id[-6:].lower()}"


def test_org_owner_uses_org_endpoint(setup: Any) -> None:
    svc, store, run, hub, _ = setup
    gh.save_config(svc.settings.home, owner="acme")
    svc.backup(run.id, "progress")
    assert hub.creates()[0][1].endswith("/orgs/acme/repos")


def test_kill_switch_stops_every_upload(setup: Any) -> None:
    svc, store, run, hub, git = setup
    store.set_killed(run.id, actor_id="owner", reason="stop")
    assert svc.backup(run.id, "run end") is None
    svc.on_commit(run.id)
    time.sleep(0.05)
    assert not git.calls and not hub.calls
    assert not events(store, run.id, EventType.BACKUP_PUSHED, EventType.BACKUP_FAILED)


def test_secret_looking_content_refuses_the_upload(setup: Any) -> None:
    svc, store, run, hub, git = setup
    svc._scan = lambda run_id: [(".env", ["aws_key"])]
    out = svc.backup(run.id, "progress")
    assert out and out["ok"] is False and ".env" in out["error"]
    assert not git.pushes()


def test_token_never_in_argv_events_or_errors(setup: Any) -> None:
    svc, store, run, hub, git = setup
    svc.backup(run.id, "progress")
    for argv, env in git.calls:
        assert TOKEN not in " ".join(argv)
        assert all(TOKEN not in v for v in env.values()), "only its base64 form, in the header env"
    git.rc, git.err = 1, f"fatal: auth failed for {TOKEN}"
    out = svc.backup(run.id, "progress")
    assert out and out["ok"] is False and TOKEN not in out["error"]
    for e in store.events.query(run.id):
        assert TOKEN not in str(e.payload)


def test_failure_becomes_event_never_raises(setup: Any) -> None:
    svc, store, run, hub, _ = setup
    hub.fail_create = 403
    out = svc.backup(run.id, "progress")
    assert out and out["ok"] is False
    (evt,) = events(store, run.id, EventType.BACKUP_FAILED)
    assert "403" in evt.payload["error"]


def test_off_unconfigured_or_no_history_is_a_noop(setup: Any) -> None:
    svc, store, run, hub, git = setup
    gh.save_config(svc.settings.home, enabled=False)
    assert svc.backup(run.id, "progress") is None
    gh.save_config(svc.settings.home, enabled=True)
    gh.clear_token(svc.settings.home)
    assert svc.backup(run.id, "progress") is None
    gh.save_token(svc.settings.home, TOKEN)
    other = store.create_run(Run(goal="new", company_budget_usd=1.0))
    assert svc.backup(other.id, "progress") is None, "no git history yet"
    assert not git.calls
    assert not events(store, run.id, EventType.BACKUP_PUSHED, EventType.BACKUP_FAILED)


def _wait(store: InMemoryStore, run_id: str, n: int) -> None:
    for _ in range(200):
        if len(events(store, run_id, EventType.BACKUP_PUSHED)) >= n:
            return
        time.sleep(0.01)


def test_on_commit_throttles_unless_a_new_verdict(setup: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, store, run, hub, _ = setup
    svc.on_commit(run.id)
    _wait(store, run.id, 1)
    svc.on_commit(run.id)  # inside the throttle window: skipped
    time.sleep(0.05)
    assert len(events(store, run.id, EventType.BACKUP_PUSHED)) == 1
    store.events.emit(run.id, EventType.TEST_VERDICT, "tester", payload={"passed": True})
    svc.on_commit(run.id)
    _wait(store, run.id, 2)
    pushed = events(store, run.id, EventType.BACKUP_PUSHED)
    assert len(pushed) == 2 and pushed[-1].payload["reason"] == "tester verdict"
    monkeypatch.setattr(bk, "THROTTLE_S", 0.0)
    svc.on_commit(run.id)
    _wait(store, run.id, 3)
    assert events(store, run.id, EventType.BACKUP_PUSHED)[-1].payload["reason"] == "progress"


# ---- end to end: the scripted demo company on the connected account ------------------


def test_demo_run_uses_one_project_repo_and_finishes_on_main(settings: Settings) -> None:
    from aicorp.demo import DEMO_GOAL, build_demo_llm
    from aicorp.runtime.company import Company
    from aicorp.services import build_services
    from aicorp.tools.base import extra_tools_for_role

    gh.save_token(settings.home, TOKEN)
    gh.save_config(settings.home, owner="acme", enabled=True)
    assert "repo_commit_push" in extra_tools_for_role("builder", settings)
    assert "repo_create" not in extra_tools_for_role("ceo", settings), "created automatically"
    assert "repo_merge" in extra_tools_for_role("ceo", settings)
    services = build_services(settings, llm=build_demo_llm())
    hub, git = FakeGitHub(), FakeGit()
    services.backup = BackupService(settings, services.store, transport=hub, git_runner=git)
    company = Company(services)
    started = company.start(DEMO_GOAL)
    report = company.approve(started.run_id)
    assert report.status == "finished", report.failure_reason
    pushed = events(services.store, started.run_id, EventType.BACKUP_PUSHED)
    assert pushed and pushed[-1].payload["reason"] == "run end"
    assert "main" in pushed[-1].payload["branches"]
    assert pushed[-1].payload["url"] == "https://github.com/acme/build-a-cli-todo-app-in-python-with-add-list-done"
    assert len(hub.creates()) == 1
    assert not events(services.store, started.run_id, EventType.BACKUP_FAILED)


# ---- required output: the verified report ------------------------------------------------


def test_demo_run_ships_a_verified_report(settings: Settings) -> None:
    from aicorp.demo import DEMO_GOAL, build_demo_llm
    from aicorp.roles.report import REPORT_FILE
    from aicorp.runtime.company import Company
    from aicorp.services import build_services

    services = build_services(settings, llm=build_demo_llm())
    company = Company(services)
    started = company.start(DEMO_GOAL)
    report = company.approve(started.run_id)
    assert report.status == "finished"
    ws = services.workspaces.get(started.run_id)
    text = (ws.root / REPORT_FILE).read_text(encoding="utf-8")
    assert "Final verdict: **PASSED**" in text
    assert "| The team's own tests | 0 | pass |" in text
    assert "not run end to end" in text
    assert "README" in text
    assert REPORT_FILE in ws.list_files(), "committed with the final snapshot"


def test_readme_status(tmp_path) -> None:  # noqa: ANN001
    from aicorp.roles.report import readme_status

    assert readme_status(tmp_path)[0] is False
    (tmp_path / "README.md").write_text("# Todo\n\nA todo app.\n", encoding="utf-8")
    assert readme_status(tmp_path)[0] is False
    (tmp_path / "README.md").write_text("# Todo\n\n## Run\n\npip install -r requirements.txt\npython todo.py list\n", encoding="utf-8")
    assert readme_status(tmp_path)[0] is True
