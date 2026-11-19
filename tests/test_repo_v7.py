"""V7 S2: the repo module with the local backend (no network): roles, one repo per project,
branch rules, limits, the merge gate (fresh tester verdict for the exact PR head), the kill
switch, and the token never leaking."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest

from aicorp.config import Settings
from aicorp.errors import Halted, ToolDenied
from aicorp.models.events import EventType
from aicorp.models.org import utcnow
from aicorp.models.run import Verdict
from aicorp.repos.manager import RepoDenied, RepoDisabled, RepoManager, valid_branch
from aicorp.roles.tester import _head_info, _with_head
from aicorp.runtime.run_ops import end_run
from aicorp.tools.base import allowed_tools
from tests.test_tools import Company

FAKE_TOKEN = "ghp_" + "Zq9" * 12  # recognisable, looks like a GitHub token


@pytest.fixture
def rsettings(settings: Settings) -> Settings:
    return settings.model_copy(update={"repo_backend": "local", "github_token": FAKE_TOKEN})


@pytest.fixture
def co(rsettings: Settings) -> Company:
    return enable_repo(Company(rsettings), rsettings)


def enable_repo(c: Company, rsettings: Settings) -> Company:
    c.services.repos = RepoManager(rsettings, c.store)
    for a in c.store.list_agents(c.run.id):  # offer the repo tools like a switched-on run
        extra = [t for t in allowed_tools(a.role, rsettings) if t.startswith("repo_")]
        c.store.agents[a.id] = a.model_copy(update={"tools": [*a.tools, *extra]})
    return c


def emit_verdict(co: Company, passed: bool = True) -> Verdict:
    """A test.verdict emitted the way run_tester does (HEAD commit + branch recorded)."""
    v = _with_head(Verdict(
        passed=passed, exit_code=0 if passed else 1, test_command="pytest", output_tail="",
        review_passed=passed, attempt=1), _head_info(co.services, co.run.id))
    co.store.events.emit(co.run.id, EventType.TEST_VERDICT, co.tester.id,
                         payload=v.model_dump(mode="json"))
    return v


def ship(co: Company, branch: str = "feature/add", fname: str = "app.py", text: str = "x = 1\n") -> str:
    """CEO creates the repo (once), builder branches, writes, pushes and opens a PR."""
    if not co.events(EventType.REPO_CREATED):
        assert co.call("ceo", "repo_create", {"project_name": "URL Shortener"}).ok
    assert co.call("builder", "repo_branch", {"branch": branch}).ok
    co.ws.write_text(fname, text)
    r = co.call("builder", "repo_commit_push", {"branch": branch, "message": "add app"})
    assert r.ok, r.output
    return branch


def backend(co: Company):  # noqa: ANN201
    return co.services.repos._backend()


def test_end_to_end_merge_after_passing_verdict(co: Company) -> None:
    ship(co)
    r = co.call("builder", "repo_open_pr", {"branch": "feature/add", "title": "Add app", "body": "b"})
    assert r.ok, r.output
    v = emit_verdict(co)
    assert v.commit and v.tree and v.branch == "feature/add"
    m = co.call("ceo", "repo_merge", {"pr": 1})
    assert m.ok, m.output
    repo = co.events(EventType.REPO_CREATED)[-1].payload["repo"]
    assert "app.py" in backend(co).list_files(repo, "main")
    assert backend(co).get_pr(repo, 1).state == "merged"
    kinds = [e.type for e in co.store.events.query(co.run.id)
             if e.type.value.startswith("repo.")]
    assert kinds == [EventType.REPO_CREATED, EventType.REPO_BRANCH_CREATED, EventType.REPO_PUSHED,
                     EventType.REPO_PR_OPENED, EventType.REPO_MERGED]
    pushed = co.events(EventType.REPO_PUSHED)[0].payload
    assert pushed["commits_in_run"] == 1 and pushed["sha"] == v.commit


def test_failing_verdict_denies_merge(co: Company) -> None:
    ship(co)
    co.call("builder", "repo_open_pr", {"branch": "feature/add", "title": "t"})
    emit_verdict(co, passed=False)
    r = co.call("ceo", "repo_merge", {"pr": 1})
    assert not r.ok and "tester approval missing/stale" in r.output
    d = co.events(EventType.REPO_DENIED)[-1].payload
    assert d["reason"] == "tester approval missing/stale" and d["tool"] == "repo_merge"
    assert not co.events(EventType.REPO_MERGED)


def test_no_verdict_denies_merge(co: Company) -> None:
    ship(co)
    co.call("builder", "repo_open_pr", {"branch": "feature/add", "title": "t"})
    r = co.call("ceo", "repo_merge", {"pr": 1})
    assert not r.ok and "tester approval" in r.output


def test_push_after_verdict_makes_approval_stale_and_needs_a_new_one(co: Company) -> None:
    ship(co)
    co.call("builder", "repo_open_pr", {"branch": "feature/add", "title": "t"})
    emit_verdict(co)
    co.ws.write_text("app.py", "x = 2\n")  # a fixer pushes a new head after the verdict
    assert co.call("builder", "repo_commit_push", {"branch": "feature/add", "message": "fix"}).ok
    r = co.call("ceo", "repo_merge", {"pr": 1})
    assert not r.ok and "tester approval missing/stale" in r.output
    emit_verdict(co)  # the tester re-tests the new head
    assert co.call("ceo", "repo_merge", {"pr": 1}).ok


def test_unchanged_tree_with_a_moved_head_is_approved(co: Company) -> None:
    ship(co)
    co.call("builder", "repo_open_pr", {"branch": "feature/add", "title": "t"})
    v = emit_verdict(co)
    co.ws.switch_branch("another-branch")  # HEAD / branch name differ from the verdict's
    assert co.ws.current_branch() != v.branch
    assert co.call("ceo", "repo_merge", {"pr": 1}).ok


def test_auto_commits_do_not_matter_only_the_content(co: Company) -> None:
    ship(co)
    co.call("builder", "repo_open_pr", {"branch": "feature/add", "title": "t"})
    pushed = co.events(EventType.REPO_PUSHED)[-1].payload["sha"]
    # a runtime auto-commit of a new file moves HEAD and changes the tree: not approved
    co.ws.write_text("extra.py", "1\n")
    co.ws.commit("auto", author="x")
    assert co.ws.head_sha() != pushed
    emit_verdict(co)
    assert not co.call("ceo", "repo_merge", {"pr": 1}).ok
    # push that tree, re-test; later auto-commit and tester commits (no content change)
    assert co.call("builder", "repo_commit_push", {"branch": "feature/add", "message": "m"}).ok
    emit_verdict(co)
    co.ws.commit("tester: nothing", author="t")
    assert co.call("ceo", "repo_merge", {"pr": 1}).ok


@pytest.mark.parametrize("commit_edit", [True, False])
def test_work_tree_edited_after_the_push_is_not_approved(co: Company, commit_edit: bool) -> None:
    """Builder pushes A, edits (committed or not), the tester passes the EDITED tree: the
    verdict tree differs from A's tree, so A never merges."""
    ship(co)
    co.call("builder", "repo_open_pr", {"branch": "feature/add", "title": "t"})
    co.ws.write_text("app.py", "x = 'edited'\n")
    if commit_edit:
        co.ws.commit("auto", author="x")
    emit_verdict(co)
    r = co.call("ceo", "repo_merge", {"pr": 1})
    assert not r.ok and "tester approval missing/stale" in r.output
    assert not co.events(EventType.REPO_MERGED)


def test_verdict_without_a_tree_is_refused(co: Company) -> None:
    ship(co)
    co.call("builder", "repo_open_pr", {"branch": "feature/add", "title": "t"})
    co.store.events.emit(co.run.id, EventType.TEST_VERDICT, co.tester.id, payload={
        "passed": True, "exit_code": 0, "test_command": "x", "output_tail": "",
        "review_passed": True, "attempt": 1, "commit": co.ws.head_sha()})
    assert not co.call("ceo", "repo_merge", {"pr": 1}).ok
    co.store.events.emit(co.run.id, EventType.TEST_VERDICT, co.tester.id, payload={
        "passed": True, "exit_code": 0, "test_command": "x", "output_tail": "",
        "review_passed": True, "attempt": 2, "tree": "0" * 40})
    assert not co.call("ceo", "repo_merge", {"pr": 1}).ok


def test_the_real_tester_path_then_merge(rsettings: Settings) -> None:
    from aicorp.roles.tester import prepare_tests, run_tester
    from tests.test_tester_v3 import GOOD_ACC, _co, _split, _write_tests

    def setup() -> Company:
        c = enable_repo(_co(rsettings), rsettings)
        hidden, visible = _split(c)
        c.services.llm.add("tester@prepare", _write_tests(  # type: ignore[attr-defined]
            {hidden: GOOD_ACC.replace("acc_add", "acc_hidden"), visible: GOOD_ACC}))
        prepare_tests(c.services, c.run.id)
        ship(c, fname="extra.py")
        assert c.call("builder", "repo_open_pr", {"branch": "feature/add", "title": "t"}).ok
        return c

    c = setup()
    v = run_tester(c.services, c.run.id)
    assert v.passed and v.tree
    assert c.call("ceo", "repo_merge", {"pr": 1}).ok

    # a work tree edited after the push: the tester passes the edited tree, which was never
    # pushed, so the pushed commit does not merge
    c2 = setup()
    c2.ws.write_text("extra.py", "y = 2\n")  # uncommitted edit
    assert run_tester(c2.services, c2.run.id).passed
    assert not c2.call("ceo", "repo_merge", {"pr": 1}).ok


def test_merge_is_pinned_to_the_approved_head(co: Company) -> None:
    ship(co)
    co.call("builder", "repo_open_pr", {"branch": "feature/add", "title": "t"})
    emit_verdict(co)
    b = backend(co)
    real_tree_of = b.tree_of

    def moving(repo: str, sha: str) -> str:  # the branch tip moves between gate and merge
        from aicorp.repos.local import run_git

        out = real_tree_of(repo, sha)
        gd = b._git_dir(repo)
        blob = run_git(gd, "hash-object", "-w", "--stdin", input_text="evil\n").strip()
        tree = run_git(gd, "mktree", input_text=f"100644 blob {blob}\tevil.py\n").strip()
        c = run_git(gd, "commit-tree", tree, "-p", sha, "-m", "late").strip()
        run_git(gd, "update-ref", "refs/heads/feature/add", c)
        return out

    b.tree_of = moving  # type: ignore[method-assign]
    r = co.call("ceo", "repo_merge", {"pr": 1})
    assert not r.ok and "moved" in r.output
    repo = co.events(EventType.REPO_CREATED)[-1].payload["repo"]
    assert "evil.py" not in b.list_files(repo, "main")


def test_github_backend_is_refused_when_agent_code_runs_on_the_host(
        co: Company, rsettings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    from aicorp.workspace import sandbox as sb

    co.services.repos.settings = rsettings.model_copy(
        update={"repo_backend": "github", "sandbox": "subprocess"})
    r = co.call("ceo", "repo_create", {"project_name": "p"})
    assert not r.ok and "use Docker" in r.output
    assert co.events(EventType.REPO_DENIED)[-1].payload["tool"] == "repo_create"
    monkeypatch.setattr(sb, "docker_available", lambda *a, **k: False)
    co.services.repos.settings = rsettings.model_copy(
        update={"repo_backend": "github", "sandbox": "auto"})
    assert not co.call("ceo", "repo_create", {"project_name": "p"}).ok
    monkeypatch.setattr(sb, "docker_available", lambda *a, **k: True)
    r = co.call("ceo", "repo_create", {"project_name": "p"})
    assert "use Docker" not in r.output  # allowed to proceed (then fails: no real GitHub)
    # the local backend is never affected
    co.services.repos.settings = rsettings
    co.services.repos.backend = None
    assert co.call("ceo", "repo_create", {"project_name": "p"}).ok


def test_secret_content_is_never_pushed(co: Company) -> None:
    co.call("ceo", "repo_create", {"project_name": "p"})
    co.call("builder", "repo_branch", {"branch": "feature/s"})
    co.ws.write_text("config.py", f'KEY = "{FAKE_TOKEN}"\n')
    r = co.call("builder", "repo_commit_push", {"branch": "feature/s", "message": "m"})
    assert not r.ok and "config.py" in r.output and FAKE_TOKEN not in r.output
    d = co.events(EventType.REPO_DENIED)[-1].payload
    assert d["files"] == ["config.py"] and FAKE_TOKEN not in json.dumps(d)
    assert not co.events(EventType.REPO_PUSHED)
    co.ws.write_text("config.py", "KEY = None\n")
    assert co.call("builder", "repo_commit_push", {"branch": "feature/s", "message": "m"}).ok


def test_a_kill_from_another_process_denies_before_end_run(co: Company) -> None:
    co.call("ceo", "repo_create", {"project_name": "p"})
    co.store.set_killed(co.run.id, actor_id="owner", reason="x")  # no end_run yet
    mgr: RepoManager = co.services.repos
    with pytest.raises(RepoDenied, match="killed"):
        mgr.create_branch(co.run.id, co.agent("builder"), "", "feature/x")
    assert co.events(EventType.REPO_DENIED)[-1].payload["tool"] == "repo_branch"


def test_revoke_without_a_repo_emits_once(co: Company) -> None:
    co.services.repos.revoke_run(co.run.id, "end")
    co.services.repos.revoke_run(co.run.id, "end")
    ev = co.events(EventType.REPO_TOKEN_REVOKED)
    assert len(ev) == 1 and ev[0].payload["repo"] is None


def test_role_denials(co: Company) -> None:
    mgr: RepoManager = co.services.repos
    with pytest.raises(RepoDenied):  # builder may not create or merge
        mgr.create_repo(co.run.id, co.agent("builder"), "p", True)
    mgr.create_repo(co.run.id, co.ceo, "p", True)
    fixer = co.agent("builder").model_copy(update={"role": "fixer"})
    mgr.create_branch(co.run.id, fixer, "", "feature/fixer")  # the fixer may branch
    for agent in (co.ceo, co.agent("planner"), co.tester):
        with pytest.raises(RepoDenied):
            mgr.create_branch(co.run.id, agent, "", "feature/x")
        with pytest.raises(RepoDenied):
            mgr.commit_push(co.run.id, agent, "", "feature/x", "m", str(co.ws.root))
        with pytest.raises(RepoDenied):
            mgr.open_pr(co.run.id, agent, "", "feature/x", "t", "")
    with pytest.raises(RepoDenied):
        mgr.merge_pr(co.run.id, co.agent("builder"), "", 1)
    assert len(co.events(EventType.REPO_DENIED)) >= 10
    # through the registry: the tool allowlist stops a planner before the manager
    r = co.call("planner", "repo_create", {"project_name": "x"})
    assert not r.ok


def test_one_repo_per_project(co: Company) -> None:
    assert co.call("ceo", "repo_create", {"project_name": "alpha"}).ok
    r = co.call("ceo", "repo_create", {"project_name": "beta"})
    assert not r.ok and "one repo per project" in r.output
    assert len(co.events(EventType.REPO_CREATED)) == 1


def test_repo_name_collision_gets_a_suffix(co: Company, rsettings: Settings) -> None:
    backend(co).create_repo("taken", private=True)
    assert co.call("ceo", "repo_create", {"project_name": "Taken"}).ok
    assert co.events(EventType.REPO_CREATED)[-1].payload["repo"].startswith("taken-")


@pytest.mark.parametrize("bad", ["main", "MAIN", "master", "../x", "a..b", "a//b", "/abs", "x.lock",
                                 "a/.hidden", "refs/heads/x", "with space", "a\\b", "x" * 101,
                                 "", "-lead", "end/", "HEAD", "a@{b"])
def test_branch_validation(co: Company, bad: str) -> None:
    assert valid_branch(bad) is not None
    assert co.call("ceo", "repo_create", {"project_name": "p"}).ok
    r = co.call("builder", "repo_branch", {"branch": bad})
    assert not r.ok
    r = co.call("builder", "repo_commit_push", {"branch": bad, "message": "m"})
    assert not r.ok
    assert not co.events(EventType.REPO_BRANCH_CREATED)


def test_nobody_pushes_directly_to_main(co: Company) -> None:
    ship(co)
    co.ws.write_text("evil.py", "1\n")
    r = co.call("builder", "repo_commit_push", {"branch": "main", "message": "m"})
    assert not r.ok and "protected" in r.output
    repo = co.events(EventType.REPO_CREATED)[-1].payload["repo"]
    assert "evil.py" not in backend(co).list_files(repo, "main")


def test_push_needs_a_created_branch_and_the_project_repo(co: Company) -> None:
    co.call("ceo", "repo_create", {"project_name": "p"})
    assert not co.call("builder", "repo_commit_push", {"branch": "feature/x", "message": "m"}).ok
    assert not co.call("builder", "repo_branch", {"repo": "someone-else", "branch": "feature/x"}).ok


def test_commit_limit(co: Company, rsettings: Settings) -> None:
    co.services.repos.settings = rsettings.model_copy(update={"repo_max_commits_per_run": 2})
    ship(co)
    co.ws.write_text("b.py", "2\n")
    assert co.call("builder", "repo_commit_push", {"branch": "feature/add", "message": "2"}).ok
    co.ws.write_text("c.py", "3\n")
    r = co.call("builder", "repo_commit_push", {"branch": "feature/add", "message": "3"})
    assert not r.ok and "commit limit" in r.output
    assert co.events(EventType.REPO_DENIED)[-1].payload["limit"] == "repo_max_commits_per_run"
    assert len(co.events(EventType.REPO_PUSHED)) == 2


def test_push_per_hour_limit_uses_event_timestamps(co: Company, rsettings: Settings) -> None:
    co.services.repos.settings = rsettings.model_copy(update={"repo_max_pushes_per_hour": 2})
    ship(co)
    co.ws.write_text("b.py", "2\n")
    assert co.call("builder", "repo_commit_push", {"branch": "feature/add", "message": "2"}).ok
    co.ws.write_text("c.py", "3\n")
    r = co.call("builder", "repo_commit_push", {"branch": "feature/add", "message": "3"})
    assert not r.ok and "push limit" in r.output
    # the window slides: pushes older than an hour no longer count
    for i, e in enumerate(co.store.events._events):
        if e.type == EventType.REPO_PUSHED:
            co.store.events._events[i] = e.model_copy(update={"ts": utcnow() - timedelta(hours=2)})
    assert co.call("builder", "repo_commit_push", {"branch": "feature/add", "message": "3"}).ok


def test_nothing_new_is_not_a_second_push(co: Company) -> None:
    ship(co)
    r = co.call("builder", "repo_commit_push", {"branch": "feature/add", "message": "again"})
    assert r.ok and "nothing new" in r.output
    assert len(co.events(EventType.REPO_PUSHED)) == 1


def test_secrets_in_arguments_are_refused(co: Company) -> None:
    ship(co)
    # the registry's policy layer
    r = co.call("builder", "repo_open_pr", {"branch": "feature/add", "title": "t",
                                            "body": f"token {FAKE_TOKEN}"})
    assert not r.ok and "secret" in r.output
    r = co.call("builder", "repo_commit_push", {"branch": "feature/add", "message": FAKE_TOKEN})
    assert not r.ok
    # defence in depth: the manager alone refuses too
    mgr: RepoManager = co.services.repos
    with pytest.raises(RepoDenied, match="secret"):
        mgr.open_pr(co.run.id, co.agent("builder"), "", "feature/add", "t",
                    "key sk-" + "a" * 30)
    with pytest.raises(RepoDenied, match="secret"):
        mgr.commit_push(co.run.id, co.agent("builder"), "", "feature/add",
                        "AKIA" + "A" * 16, str(co.ws.root))
    assert not co.events(EventType.REPO_PR_OPENED)


def test_title_and_message_are_capped(co: Company) -> None:
    ship(co)
    co.ws.write_text("z.py", "1\n")
    long = "m" * 5000
    assert co.call("builder", "repo_commit_push", {"branch": "feature/add", "message": long}).ok
    assert co.call("builder", "repo_open_pr", {"branch": "feature/add", "title": "t" * 999,
                                               "body": "b" * 9000}).ok
    ev = co.events(EventType.REPO_PR_OPENED)[-1].payload
    assert len(ev["title"]) == 200


def test_kill_switch_revokes_and_later_calls_are_refused(co: Company) -> None:
    ship(co)
    co.services.killswitch.engage(co.run.id, reason="stop")
    with pytest.raises(Halted):  # the registry gate stops every tool of a killed run
        co.call("builder", "repo_branch", {"branch": "feature/two"})
    end_run(co.services, co.run.id, "halted", "killswitch")  # what the runner does on a kill
    rev = co.events(EventType.REPO_TOKEN_REVOKED)
    assert len(rev) == 1 and rev[0].payload["reason"] == "killswitch"
    co.services.repos.revoke_run(co.run.id, "again")  # idempotent
    assert len(co.events(EventType.REPO_TOKEN_REVOKED)) == 1
    mgr: RepoManager = co.services.repos
    for call in (lambda: mgr.create_branch(co.run.id, co.agent("builder"), "", "feature/two"),
                 lambda: mgr.commit_push(co.run.id, co.agent("builder"), "", "feature/add", "m",
                                         str(co.ws.root)),
                 lambda: mgr.open_pr(co.run.id, co.agent("builder"), "", "feature/add", "t", ""),
                 lambda: mgr.merge_pr(co.run.id, co.ceo, "", 1)):
        with pytest.raises(RepoDenied, match="revoked"):
            call()


def test_revoke_run_calls_the_backend_and_is_a_no_op_when_off(rsettings: Settings) -> None:
    calls: list[str] = []

    class B:
        def revoke(self) -> None:
            calls.append("revoke")

    from tests.fakes import InMemoryStore

    store = InMemoryStore()
    RepoManager(rsettings.model_copy(update={"repo_backend": "off"}), store, B()).revoke_run("r", "x")  # type: ignore[arg-type]
    assert calls == [] and not store.events.query("r")
    m = RepoManager(rsettings, store, B())  # type: ignore[arg-type]
    m.revoke_run("r", "end")
    m.revoke_run("r", "end")
    assert calls == ["revoke"]


def test_disabled_module(settings: Settings) -> None:
    from tests.fakes import InMemoryStore

    m = RepoManager(settings, InMemoryStore())
    assert not m.enabled
    with pytest.raises(RepoDisabled):
        m.create_repo("r", object(), "p", True)


def test_tool_denied_not_a_crash(co: Company, rsettings: Settings) -> None:
    from aicorp.tools.base import ToolContext
    from aicorp.tools.repo_tools import REPO_CREATE, RepoCreateArgs

    ctx = ToolContext(services=co.services, run_id=co.run.id, agent=co.agent("builder"))
    with pytest.raises(ToolDenied):
        REPO_CREATE.handler(ctx, RepoCreateArgs(project_name="x"))


def test_token_never_appears_anywhere(co: Company, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    outputs: list[str] = []
    outputs.append(co.call("ceo", "repo_create", {"project_name": "p"}).output)
    outputs.append(co.call("builder", "repo_branch", {"branch": "feature/a"}).output)
    co.ws.write_text("a.py", "1\n")
    outputs.append(co.call("builder", "repo_commit_push", {"branch": "feature/a", "message": "m"}).output)
    outputs.append(co.call("builder", "repo_open_pr", {"branch": "feature/a", "title": "t"}).output)
    emit_verdict(co)
    outputs.append(co.call("ceo", "repo_merge", {"pr": 1}).output)
    outputs.append(co.call("builder", "repo_open_pr", {"branch": "feature/a", "title": FAKE_TOKEN}).output)
    end_run(co.services, co.run.id, "halted", "killswitch")
    blob = json.dumps([e.model_dump(mode="json") for e in co.store.events.query(co.run.id)])
    blob += "\n".join(outputs) + caplog.text
    assert FAKE_TOKEN not in blob and "ghp_" not in blob
    assert not re.search(r"https?://[^/\s]*@", blob)  # no credentialed URL
    # the planted token is also not in the repo or its PR table
    root = Path(co.services.settings.home) / "repos"
    for p in root.rglob("*.json"):
        assert FAKE_TOKEN not in p.read_text(encoding="utf-8")
