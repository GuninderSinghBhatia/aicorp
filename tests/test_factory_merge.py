"""Software factory Task 8: merge each reviewed task, a PR per task on GitHub, merge
conflicts go to a fixer, optional owner approval before merging."""

from __future__ import annotations

from typing import Any

import pytest

from aicorp.config import Settings
from aicorp.errors import Halted
from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM, AgentSpec, OrgProposal, RoleProposal, TaskPlan
from aicorp.models.run import Run
from aicorp.repos.manager import PullRequest
from aicorp.runtime import factory
from aicorp.runtime import tasks as tasks_mod
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.services import Services, build_services
from aicorp.tools.base import ToolContext


class FakeRepo:
    def __init__(self, *, fail_open: bool = False) -> None:
        self.pushed: list[str] = []
        self.prs: list[tuple[str, str, str]] = []
        self.fail_open = fail_open

    def push(self, repo: str, branch: str, workdir: str) -> str:
        self.pushed.append(branch)
        return f"sha-{branch}"

    def open_pr(self, repo: str, branch: str, title: str, body: str) -> PullRequest:
        if self.fail_open:
            raise RuntimeError("GitHub is down")
        self.prs.append((branch, title, body))
        return PullRequest(number=len(self.prs), url=f"https://x/pr/{len(self.prs)}", title=title,
                           branch=branch, head_sha=f"sha-{branch}", state="open")


def _run(settings: Settings, plans: list[TaskPlan], *, fixer: bool = False,
         repo: FakeRepo | None = None) -> tuple[Services, str, dict[str, AgentSpec]]:
    if repo is not None:
        settings.repo_backend = "local"
    s = build_services(settings, llm=FakeLLM())
    if repo is not None:
        s.repos.backend = repo
    run = s.store.create_run(Run(goal="g", company_budget_usd=5.0))
    s.workspaces.create(run.id)
    factory.mark(s, run.id, "medium")
    proposal = OrgProposal(roles=[RoleProposal(name="b", role="builder", team="e",
                                               system_prompt="b", tools=[], budget_usd=0.1)],
                           spec="s", acceptance_criteria=["c"], tasks=plans)
    s.store.approve_org(run.id, proposal, actor_id="owner")
    if repo is not None:
        s.store.events.emit(run.id, EventType.REPO_CREATED, SYSTEM,
                            payload={"repo": "me/project", "url": "https://x"})

    def agent(name: str, role: str, tools: list[str]) -> AgentSpec:
        return s.store.add_agent(AgentSpec(
            run_id=run.id, name=name, role=role, team="e", parent_id=None, reports_to="owner",
            system_prompt="x", tools=tools, model=settings.model_for_role(role),
            budget_usd=0.5, depth=1), actor_id=SYSTEM)

    agents = {"ceo": agent("ceo", "ceo", ["send_memo"])}
    for i in range(len(plans)):
        agents[f"b{i + 1}"] = agent(f"builder-{i + 1}", "builder", ["write_file", "task_done"])
    if fixer:
        agents["fixer"] = agent("fixer", "fixer", ["write_file", "task_done"])
    tasks_mod.add_proposal_tasks(s, run.id, proposal, actor_id=agents["ceo"].id, factory=True)
    factory.ensure_main_branch(s, run.id)
    factory.auto_assign(s, run.id)
    return s, run.id, agents


def _build(s: Services, rid: str, agent: AgentSpec, task_id: str, files: dict[str, str]) -> None:
    ctx = ToolContext(services=s, run_id=rid, agent=agent)
    for path, content in files.items():
        assert s.tools.execute(ctx, "write_file", {"path": path, "content": content}).ok
    res = s.tools.execute(ctx, "task_done", {"task_id": task_id, "summary": f"built {task_id}"})
    assert res.ok, res.output
    t = tasks_mod.get_task(s, rid, task_id)
    for type_, payload in (
            (EventType.TASK_VERDICT, {"passed": True, "failures": [], "attempt": 1,
                                      "commit": t.commit}),
            (EventType.TASK_REVIEWED, {"approved": True, "reviews": [], "attempt": 1})):
        s.store.events.emit(rid, type_, SYSTEM, payload={"task_id": task_id, **payload})
    assert tasks_mod.get_task(s, rid, task_id).status == "merging"


def _plans(n: int) -> list[TaskPlan]:
    return [TaskPlan(title=f"t{i}", spec="s", acceptance_criteria=["c"]) for i in range(n)]


def test_main_branch_is_main(settings: Settings) -> None:
    s, rid, _ = _run(settings, _plans(1))
    assert s.workspaces.get(rid).current_branch() == "main"


def test_clean_merge_marks_passed_and_removes_worktree(settings: Settings) -> None:
    s, rid, a = _run(settings, _plans(1))
    _build(s, rid, a["b1"], "T1", {"a.py": "x = 1\n"})
    wt = factory.task_workspace(s, rid, "T1").root
    rep = factory.merge_task(s, rid, "T1")
    assert rep.merged and rep.sha and rep.conflicts == []
    t = tasks_mod.get_task(s, rid, "T1")
    assert (t.status, t.merged_sha) == ("passed", rep.sha)
    assert (s.workspaces.get(rid).root / "a.py").read_text() == "x = 1\n"
    assert not wt.exists()
    [h] = [e.payload for e in s.store.events.query(rid, types=[EventType.HANDOFF])
           if e.payload["schema"] == "MergeReport"]
    assert h["to_id"] == a["ceo"].id


def test_merge_conflict_goes_to_fixer(settings: Settings) -> None:
    s, rid, a = _run(settings, _plans(2), fixer=True)
    _build(s, rid, a["b1"], "T1", {"shared.py": "one\n"})
    _build(s, rid, a["b2"], "T2", {"shared.py": "two\n"})
    assert factory.merge_task(s, rid, "T1").merged
    rep = factory.merge_task(s, rid, "T2")
    assert not rep.merged and rep.conflicts == ["shared.py"]
    t = tasks_mod.get_task(s, rid, "T2")
    assert (t.status, t.assignee_id) == ("assigned", a["fixer"].id)
    wt = factory.task_workspace(s, rid, "T2")
    assert "<<<<<<<" in (wt.root / "shared.py").read_text()
    memo = s.store.unread_memos(a["fixer"].id)[-1]
    assert "shared.py" in memo.body and "task_done" in memo.body
    assert factory.workspace_for(s, rid, a["fixer"].id).root == wt.root
    # The fixer resolves it; the next pass merges.
    ctx = ToolContext(services=s, run_id=rid, agent=a["fixer"])
    assert s.tools.execute(ctx, "write_file", {"path": "shared.py", "content": "one\ntwo\n"}).ok
    assert s.tools.execute(ctx, "task_done", {"task_id": "T2", "summary": "resolved"}).ok
    t = tasks_mod.get_task(s, rid, "T2")
    for type_, payload in ((EventType.TASK_VERDICT, {"passed": True, "failures": [],
                                                     "attempt": 1, "commit": t.commit}),
                           (EventType.TASK_REVIEWED, {"approved": True, "reviews": [],
                                                      "attempt": 1})):
        s.store.events.emit(rid, type_, SYSTEM, payload={"task_id": "T2", **payload})
    assert factory.merge_task(s, rid, "T2").merged
    assert (s.workspaces.get(rid).root / "shared.py").read_text() == "one\ntwo\n"


def test_conflict_without_fixer_goes_back_to_builder(settings: Settings) -> None:
    s, rid, a = _run(settings, _plans(2))
    _build(s, rid, a["b1"], "T1", {"shared.py": "one\n"})
    _build(s, rid, a["b2"], "T2", {"shared.py": "two\n"})
    factory.merge_task(s, rid, "T1")
    factory.merge_task(s, rid, "T2")
    assert tasks_mod.get_task(s, rid, "T2").assignee_id == a["b2"].id


def test_conflict_markers_never_merge(settings: Settings) -> None:
    s, rid, a = _run(settings, _plans(1))
    _build(s, rid, a["b1"], "T1", {"a.py": "<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> main\n"})
    rep = factory.merge_task(s, rid, "T1")
    assert not rep.merged and rep.conflicts == ["a.py"]
    assert not (s.workspaces.get(rid).root / "a.py").exists()


def test_pr_opened_when_repo_connected(settings: Settings) -> None:
    repo = FakeRepo()
    s, rid, a = _run(settings, _plans(1), repo=repo)
    _build(s, rid, a["b1"], "T1", {"a.py": "x = 1\n"})
    rep = factory.merge_task(s, rid, "T1")
    assert rep.merged and rep.pr_number == 1
    assert repo.pushed == ["task/T1", "main"]
    branch, title, body = repo.prs[0]
    assert branch == "task/T1" and title == "T1: t0" and "built T1" in body
    assert tasks_mod.get_task(s, rid, "T1").pr_number == 1
    assert s.store.events.query(rid, types=[EventType.REPO_PR_OPENED])


def test_github_error_keeps_local_merge(settings: Settings) -> None:
    s, rid, a = _run(settings, _plans(1), repo=FakeRepo(fail_open=True))
    _build(s, rid, a["b1"], "T1", {"a.py": "x = 1\n"})
    rep = factory.merge_task(s, rid, "T1")
    assert rep.merged and rep.pr_number is None and "GitHub is down" in rep.note
    assert tasks_mod.get_task(s, rid, "T1").status == "passed"


def test_no_merge_after_killswitch(settings: Settings) -> None:
    s, rid, a = _run(settings, _plans(1))
    _build(s, rid, a["b1"], "T1", {"a.py": "x = 1\n"})
    s.killswitch.engage(rid, actor_id="owner", reason="stop")
    with pytest.raises(Halted):
        factory.merge_task(s, rid, "T1")
    assert not (s.workspaces.get(rid).root / "a.py").exists()
    assert tasks_mod.get_task(s, rid, "T1").status == "merging"


def test_merge_waits_for_owner_when_approval_on(settings: Settings) -> None:
    settings.factory_merge_approval = True
    s, rid, a = _run(settings, _plans(1))
    _build(s, rid, a["b1"], "T1", {"a.py": "x = 1\n"})
    assert factory.merge_task(s, rid, "T1") is None
    assert factory.merge_task(s, rid, "T1") is None
    assert len(s.store.events.query(rid, types=[EventType.TASK_MERGE_REQUESTED])) == 1
    assert factory.awaiting_merge_approval(s, rid) == ["T1"]
    factory.decide_merge(s, rid, "T1", approve=True)
    assert factory.merge_task(s, rid, "T1").merged


def test_owner_send_back_returns_task_to_builder(settings: Settings) -> None:
    settings.factory_merge_approval = True
    s, rid, a = _run(settings, _plans(1))
    _build(s, rid, a["b1"], "T1", {"a.py": "x = 1\n"})
    factory.merge_task(s, rid, "T1")
    factory.decide_merge(s, rid, "T1", approve=False, note="Use type hints")
    t = tasks_mod.get_task(s, rid, "T1")
    assert (t.status, t.attempts) == ("assigned", 1)
    assert any("Use type hints" in f for f in t.failures)
    assert "Use type hints" in s.store.unread_memos(a["b1"].id)[-1].body


def _unused(*_: Any) -> None:
    pass


def _quiet(s: Services, rid: str) -> None:
    from aicorp.roles import tester as tester_role

    for ag in s.store.list_agents(rid):
        for m in s.store.unread_memos(ag.id):
            s.store.mark_read(m.id, reader_id=ag.id)
    tester_role.record_prepare_failure(s, rid, "skipped")
    for t in tasks_mod.board(s, rid):
        tester_role.record_task_prepare_failure(s, rid, t.id, "skipped")


def test_dispatch_sends_one_merge_node_for_all_merging(settings: Settings) -> None:
    from aicorp.runtime.dispatcher import dispatch

    s, rid, a = _run(settings, _plans(2))
    _build(s, rid, a["b1"], "T1", {"a.py": "1\n"})
    _build(s, rid, a["b2"], "T2", {"b.py": "2\n"})
    cmd = dispatch(s, {"run_id": rid, "superstep": 0})
    merges = [x for x in cmd.goto if x.node == "task_merge"]
    assert len(merges) == 1 and merges[0].arg["task_ids"] == ["T1", "T2"]


def test_dispatch_goes_to_merge_gate_when_only_approvals_wait(settings: Settings) -> None:
    from aicorp.runtime.dispatcher import dispatch

    settings.factory_merge_approval = True
    s, rid, a = _run(settings, _plans(1))
    _build(s, rid, a["b1"], "T1", {"a.py": "1\n"})
    factory.merge_task(s, rid, "T1")
    _quiet(s, rid)
    cmd = dispatch(s, {"run_id": rid, "superstep": 0})
    assert cmd.goto == "merge_gate"


def test_merge_failure_sends_task_back(settings: Settings) -> None:
    s, rid, a = _run(settings, _plans(1))
    _build(s, rid, a["b1"], "T1", {"a.py": "1\n"})
    factory.merge_failed(s, rid, "T1", "boom")
    t = tasks_mod.get_task(s, rid, "T1")
    assert t.status == "assigned" and any("boom" in f for f in t.failures)


def test_api_merge_answer_while_team_works(settings: Settings) -> None:
    from aicorp.api.runner import ThreadRunController, WrongState
    from aicorp.api.schemas import ReviewRequest

    settings.factory_merge_approval = True
    s, rid, a = _run(settings, _plans(1))
    _build(s, rid, a["b1"], "T1", {"a.py": "1\n"})
    ctl = ThreadRunController(settings, fake=True)
    with pytest.raises(WrongState):  # nothing asked yet
        ctl.review(rid, ReviewRequest(action="merge", task_id="T1", approve=True))
    factory.merge_task(s, rid, "T1")
    ctl.review(rid, ReviewRequest(action="merge", task_id="T1", approve=True))
    assert factory.merge_task(s, rid, "T1").merged
