"""Software factory Task 3: one git worktree and branch per task."""

from __future__ import annotations

from aicorp.config import Settings
from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM, AgentSpec, OrgProposal, RoleProposal, TaskPlan
from aicorp.models.run import Run
from aicorp.runtime import factory
from aicorp.runtime import tasks as tasks_mod
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.services import Services, build_services
from aicorp.tools.base import ToolContext
from aicorp.workspace.manager import WorkspaceManager


def _setup(settings: Settings) -> tuple[Services, str, AgentSpec, AgentSpec]:
    s = build_services(settings, llm=FakeLLM())
    run = s.store.create_run(Run(goal="g", company_budget_usd=1.0))
    s.workspaces.create(run.id)
    factory.mark(s, run.id, "medium")
    proposal = OrgProposal(
        roles=[RoleProposal(name="builder-1", role="builder", team="eng", system_prompt="b",
                            tools=[], budget_usd=0.1)],
        spec="s", acceptance_criteria=["c"],
        tasks=[TaskPlan(title="one", spec="s", acceptance_criteria=[], files=["a.txt"]),
               TaskPlan(title="two", spec="s", acceptance_criteria=[], files=["b.txt"])])
    s.store.approve_org(run.id, proposal, actor_id="owner")

    def agent(name: str, role: str, tools: list[str]) -> AgentSpec:
        return s.store.add_agent(AgentSpec(
            run_id=run.id, name=name, role=role, team="eng", parent_id=None,
            reports_to="owner", system_prompt="x", tools=tools,
            model=settings.model_for_role(role), budget_usd=0.2, depth=1), actor_id=SYSTEM)

    ceo = agent("ceo", "ceo", ["send_memo"])
    b1 = agent("builder-1", "builder", ["write_file", "read_file", "list_files", "task_done"])
    tasks_mod.add_proposal_tasks(s, run.id, proposal, actor_id=ceo.id, factory=True)
    return s, run.id, ceo, b1


def _assign(s: Services, run_id: str, task_id: str, agent: AgentSpec) -> None:
    s.store.events.emit(run_id, EventType.TASK_ASSIGNED, SYSTEM, payload={
        "task_id": task_id, "agent_id": agent.id, "agent_name": agent.name})


def test_task_workspace_on_own_branch(settings: Settings) -> None:
    s, rid, _, _ = _setup(settings)
    wt = factory.task_workspace(s, rid, "T1")
    main = s.workspaces.get(rid)
    assert wt.root != main.root and wt.current_branch() == "task/T1"
    wt.write_text("a.txt", "hello\n")
    sha = wt.commit("T1 work", author="builder-1")
    assert sha and not (main.root / "a.txt").exists()
    assert main.branch_sha("task/T1") == sha


def test_task_workspace_is_idempotent(settings: Settings) -> None:
    s, rid, _, _ = _setup(settings)
    first = factory.task_workspace(s, rid, "T1")
    first.write_text("a.txt", "x\n")
    again = factory.task_workspace(s, rid, "T1")
    assert again.root == first.root and (again.root / "a.txt").read_text() == "x\n"
    s2 = build_services(settings, llm=FakeLLM())  # a fresh process (resume)
    assert factory.task_workspace(s2, rid, "T1").root == first.root


def test_merge_clean_and_conflict(settings: Settings) -> None:
    s, rid, _, _ = _setup(settings)
    main = s.workspaces.get(rid)
    t1, t2 = factory.task_workspace(s, rid, "T1"), factory.task_workspace(s, rid, "T2")
    t1.write_text("shared.txt", "one\n")
    t1.commit("t1", author="b")
    t2.write_text("shared.txt", "two\n")
    t2.commit("t2", author="b")
    first = main.merge("task/T1", author="merger", message="merge T1")
    assert first.sha and first.conflicts == []
    assert (main.root / "shared.txt").read_text() == "one\n"
    second = main.merge("task/T2", author="merger", message="merge T2")
    assert second.sha is None and second.conflicts == ["shared.txt"]
    assert (main.root / "shared.txt").read_text() == "one\n"
    assert not (main.git_dir / "MERGE_HEAD").exists()
    # The fixer gets main merged into the task branch, conflict markers left in place.
    branch = main.current_branch()
    assert t2.merge_into_worktree(branch) == ["shared.txt"]
    assert "<<<<<<<" in (t2.root / "shared.txt").read_text()
    t2.write_text("shared.txt", "one\ntwo\n")
    assert t2.commit("resolved", author="fixer")
    third = main.merge("task/T2", author="merger", message="merge T2")
    assert third.sha and (main.root / "shared.txt").read_text() == "one\ntwo\n"


def test_diff_between_main_and_task(settings: Settings) -> None:
    s, rid, _, _ = _setup(settings)
    main = s.workspaces.get(rid)
    t1 = factory.task_workspace(s, rid, "T1")
    t1.write_text("a.txt", "new line\n")
    sha = t1.commit("t1", author="b")
    d = main.diff(main.current_branch(), sha)
    assert "+new line" in d and "a.txt" in d
    assert len(main.diff(main.current_branch(), sha, max_chars=10)) < 60


def test_workspace_for_routes_assigned_builder(settings: Settings) -> None:
    s, rid, ceo, b1 = _setup(settings)
    main_root = s.workspaces.get(rid).root
    assert factory.workspace_for(s, rid, b1.id).root == main_root  # no task yet
    _assign(s, rid, "T1", b1)
    assert factory.workspace_for(s, rid, b1.id).root == factory.task_workspace(s, rid, "T1").root
    assert factory.workspace_for(s, rid, ceo.id).root == main_root


def test_write_file_tool_writes_to_task_worktree(settings: Settings) -> None:
    s, rid, _, b1 = _setup(settings)
    _assign(s, rid, "T1", b1)
    res = s.tools.execute(ToolContext(services=s, run_id=rid, agent=b1), "write_file",
                          {"path": "a.txt", "content": "built\n"})
    assert res.ok, res.output
    wt = factory.task_workspace(s, rid, "T1")
    assert (wt.root / "a.txt").read_text() == "built\n"
    assert not (s.workspaces.get(rid).root / "a.txt").exists()
    res = s.tools.execute(ToolContext(services=s, run_id=rid, agent=b1), "task_done",
                          {"task_id": "T1", "summary": "done"})
    assert res.ok, res.output
    [t1, _] = tasks_mod.board(s, rid)
    assert t1.status == "testing" and s.workspaces.get(rid).branch_sha("task/T1") == t1.commit


def test_manager_paths_are_outside_the_project(settings: Settings) -> None:
    s, rid, _, _ = _setup(settings)
    wt = factory.task_workspace(s, rid, "T1")
    assert wt.root == WorkspaceManager.worktree_root(settings, rid, "T1")
    assert not wt.root.is_relative_to(s.workspaces.get(rid).root)


def test_resume_clears_stale_worktree_lock(settings: Settings) -> None:
    from aicorp.runtime.resume import _clear_stale_git_lock

    s, rid, _, _ = _setup(settings)
    wt = factory.task_workspace(s, rid, "T1")
    lock = wt.git_dir / "index.lock"
    lock.write_text("", encoding="utf-8")
    _clear_stale_git_lock(s, rid)
    assert not lock.exists()
    wt.write_text("a.txt", "ok\n")
    assert wt.commit("after resume", author="b")


def test_worktree_git_file_is_not_listed(settings: Settings) -> None:
    s, rid, _, _ = _setup(settings)
    wt = factory.task_workspace(s, rid, "T1")
    assert (wt.root / ".git").is_file()
    wt.write_text("a.txt", "x\n")
    assert wt.list_files() == ["a.txt"]
