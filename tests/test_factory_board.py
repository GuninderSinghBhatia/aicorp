"""Software factory: the task graph on the board (dependencies, file claims, review and
merge states). docs/superpowers/plans/2026-12-06-software-factory.md Task 1."""

from __future__ import annotations

import pytest

from aicorp.models.events import Event, EventType
from aicorp.models.org import TaskPlan
from aicorp.runtime import tasks as tasks_mod


def _ev(type_: EventType, **payload: object) -> Event:
    return Event(run_id="R", company_id="R", type=type_, actor_id="x", payload=payload)


def _add(tid: str, *, deps: list[str] | None = None, files: list[str] | None = None,
         factory: bool = True) -> Event:
    return _ev(EventType.TASK_ADDED, task_id=tid, title=tid, spec="s", acceptance_criteria=[],
               depends_on=deps or [], files=files or [], factory=factory)


def _board(evs: list[Event], max_attempts: int = 3) -> dict[str, tasks_mod.Task]:
    return {t.id: t for t in tasks_mod.task_board(evs, max_attempts)}


def _through_merge(tid: str) -> list[Event]:
    return [
        _ev(EventType.TASK_ASSIGNED, task_id=tid, agent_id="A", agent_name="b"),
        _ev(EventType.TASK_DONE, task_id=tid, agent_id="A", summary="", commit="c"),
        _ev(EventType.TASK_VERDICT, task_id=tid, passed=True, failures=[], attempt=1, commit="c"),
        _ev(EventType.TASK_REVIEWED, task_id=tid, approved=True, reviews=[], attempt=1),
        _ev(EventType.TASK_MERGED, task_id=tid, sha="m1", pr_number=None),
    ]


def test_dependent_task_not_ready_until_dependency_passed() -> None:
    evs = [_add("T1"), _add("T2", deps=["T1"])]
    assert [t.id for t in tasks_mod.ready_tasks(list(_board(evs).values()))] == ["T1"]
    assert tasks_mod.blocked_reason(list(_board(evs).values()), "T2") == "waiting for T1"
    evs += _through_merge("T1")
    board = list(_board(evs).values())
    assert [t.id for t in tasks_mod.ready_tasks(board)] == ["T2"]
    assert tasks_mod.blocked_reason(board, "T2") is None


def test_file_claims_block_overlapping_tasks() -> None:
    evs = [_add("T1", files=["src/api/*"]), _add("T2", files=["src/api/users.py"]),
           _add("T3", files=["src/web/index.html"]),
           _ev(EventType.TASK_ASSIGNED, task_id="T1", agent_id="A", agent_name="b")]
    board = list(_board(evs).values())
    assert [t.id for t in tasks_mod.ready_tasks(board)] == ["T3"]
    assert tasks_mod.blocked_reason(board, "T2") == "files busy: src/api/users.py (T1)"


def test_factory_task_goes_through_review_and_merge() -> None:
    evs = [_add("T1")] + _through_merge("T1")[:3]
    assert _board(evs)["T1"].status == "reviewing"
    evs.append(_through_merge("T1")[3])
    assert _board(evs)["T1"].status == "merging"
    evs.append(_through_merge("T1")[4])
    t = _board(evs)["T1"]
    assert (t.status, t.merged_sha) == ("passed", "m1")


def test_rejected_review_counts_as_attempt() -> None:
    evs = [_add("T1"), _ev(EventType.TASK_ASSIGNED, task_id="T1", agent_id="A", agent_name="b")]

    def reject(n: int) -> list[Event]:
        return [_ev(EventType.TASK_DONE, task_id="T1", agent_id="A", summary="", commit=f"c{n}"),
                _ev(EventType.TASK_VERDICT, task_id="T1", passed=True, failures=[], attempt=n,
                    commit=f"c{n}"),
                _ev(EventType.TASK_REVIEWED, task_id="T1", approved=False,
                    reviews=[{"specialty": "all", "approved": False, "comments": []}],
                    attempt=n)]

    evs += reject(1) + reject(2)
    t = _board(evs)["T1"]
    assert (t.status, t.attempts) == ("assigned", 2)
    evs += reject(3)
    assert _board(evs)["T1"].status == "failed"


def test_conflict_reassigns_to_fixer_without_attempt() -> None:
    evs = [_add("T1")] + _through_merge("T1")[:4]
    evs.append(_ev(EventType.TASK_CONFLICT, task_id="T1", files=["a.py"], fixer_id="F",
                   fixer_name="fixer"))
    t = _board(evs)["T1"]
    assert (t.status, t.assignee_id, t.assignee_name, t.attempts) == ("assigned", "F", "fixer", 0)


def test_proposal_rejects_cycle_and_unknown_dep() -> None:
    def plan(deps: list[str]) -> TaskPlan:
        return TaskPlan(title="t", spec="s", acceptance_criteria=[], depends_on=deps)

    with pytest.raises(ValueError, match=r"cycle: T1 -> T2 -> T1"):
        tasks_mod.validate_graph([plan(["T2"]), plan(["T1"])])
    with pytest.raises(ValueError, match="T1 depends on unknown T9"):
        tasks_mod.validate_graph([plan(["T9"])])
    with pytest.raises(ValueError, match="T1 depends on itself"):
        tasks_mod.validate_graph([plan(["T1"])])
    tasks_mod.validate_graph([plan([]), plan(["T1"]), plan(["T1", "T2"])])


def test_check_mode_proposal_validates_graph() -> None:
    from aicorp.models.org import OrgProposal
    from aicorp.roles.ceo import check_mode_proposal

    p = OrgProposal(roles=[], spec="s", acceptance_criteria=[], tasks=[
        TaskPlan(title="a", spec="s", acceptance_criteria=[], depends_on=["T2"]),
        TaskPlan(title="b", spec="s", acceptance_criteria=[], depends_on=["T1"])])
    with pytest.raises(ValueError, match="cycle"):
        check_mode_proposal(p, "tasks", "one_shot")


def test_non_factory_tasks_unchanged() -> None:
    evs = [_add("T1", factory=False)] + _through_merge("T1")[:3]
    assert _board(evs)["T1"].status == "passed"


def test_spec_update_folds_into_task() -> None:
    evs = [_add("T1"), _ev(EventType.TASK_SPEC_UPDATED, task_id="T1", text="Use UTC.")]
    assert _board(evs)["T1"].spec == "s\n\nUse UTC."


# ---- Task 4: auto-assign, worker pool, collision control -----------------------------

from aicorp.config import Settings  # noqa: E402
from aicorp.models.org import SYSTEM, AgentSpec, OrgProposal, RoleProposal  # noqa: E402
from aicorp.models.run import Run  # noqa: E402
from aicorp.runtime import factory  # noqa: E402
from aicorp.runtime.fake_llm import FakeLLM  # noqa: E402
from aicorp.services import build_services  # noqa: E402
from aicorp.tools.base import ToolContext  # noqa: E402


def _factory_run(settings: Settings, plans: list[TaskPlan], builders: int = 3):
    s = build_services(settings, llm=FakeLLM())
    run = s.store.create_run(Run(goal="g", company_budget_usd=1.0))
    s.workspaces.create(run.id)
    factory.mark(s, run.id, "medium")
    proposal = OrgProposal(roles=[RoleProposal(name="b", role="builder", team="e",
                                               system_prompt="b", tools=[], budget_usd=0.1)],
                           spec="s", acceptance_criteria=["c"], tasks=plans)
    s.store.approve_org(run.id, proposal, actor_id="owner")

    def agent(name: str, role: str, tools: list[str]) -> AgentSpec:
        return s.store.add_agent(AgentSpec(
            run_id=run.id, name=name, role=role, team="e", parent_id=None, reports_to="owner",
            system_prompt="x", tools=tools, model=settings.model_for_role(role),
            budget_usd=0.2, depth=1), actor_id=SYSTEM)

    ceo = agent("ceo", "ceo", ["send_memo", "assign_task", "add_tasks"])
    bs = [agent(f"builder-{i + 1}", "builder", ["write_file", "task_done"])
          for i in range(builders)]
    tasks_mod.add_proposal_tasks(s, run.id, proposal, actor_id=ceo.id, factory=True)
    return s, run.id, ceo, bs


def _plan(title: str, deps: list[str] | None = None, files: list[str] | None = None) -> TaskPlan:
    return TaskPlan(title=title, spec="s", acceptance_criteria=["c"], depends_on=deps or [],
                    files=files or [])


def test_auto_assign_respects_pool_and_deps(settings: Settings) -> None:
    plans = [_plan("a"), _plan("b"), _plan("c"), _plan("d"), _plan("e", deps=["T1"])]
    s, rid, _, bs = _factory_run(settings, plans, builders=4)
    assigned = factory.auto_assign(s, rid)
    assert assigned == ["T1", "T2", "T3"]  # pool of 3, board order
    board = {t.id: t for t in tasks_mod.board(s, rid)}
    assert {board[t].assignee_id for t in assigned} == {b.id for b in bs[:3]}
    memo = s.store.unread_memos(bs[0].id)[0]
    assert "task/T1" in memo.body and "Stop and hand off when" in memo.body
    assert factory.auto_assign(s, rid) == []  # pool full
    [ev] = [e for e in s.store.events.query(rid, types=[EventType.TASK_ASSIGNED])
            if e.payload["task_id"] == "T1"]
    assert ev.payload["by"] == "factory" and ev.payload["branch"] == "task/T1"
    assert factory.task_workspace(s, rid, "T1").root.is_dir()


def test_auto_assign_skips_file_collision(settings: Settings) -> None:
    plans = [_plan("a", files=["src/x.py"]), _plan("b", files=["src/*"]), _plan("c")]
    s, rid, _, _ = _factory_run(settings, plans)
    assert factory.auto_assign(s, rid) == ["T1", "T3"]


def test_one_task_per_builder(settings: Settings) -> None:
    s, rid, _, bs = _factory_run(settings, [_plan("a"), _plan("b")], builders=1)
    assert factory.auto_assign(s, rid) == ["T1"]
    assert factory.auto_assign(s, rid) == []


def test_manual_assign_denied_when_blocked(settings: Settings) -> None:
    s, rid, ceo, _ = _factory_run(settings, [_plan("a"), _plan("b", deps=["T1"])])
    res = s.tools.execute(ToolContext(services=s, run_id=rid, agent=ceo), "assign_task",
                          {"task_id": "T2", "agent": "builder-1"})
    assert not res.ok and "waiting for T1" in res.output


def test_manual_assign_denied_when_pool_full(settings: Settings) -> None:
    plans = [_plan("a"), _plan("b"), _plan("c"), _plan("d")]
    s, rid, ceo, _ = _factory_run(settings, plans, builders=4)
    factory.auto_assign(s, rid)
    res = s.tools.execute(ToolContext(services=s, run_id=rid, agent=ceo), "assign_task",
                          {"task_id": "T4", "agent": "builder-4"})
    assert not res.ok and "the worker pool is full (3 in progress)" in res.output


def test_dispatch_auto_assigns_and_fans_out(settings: Settings) -> None:
    from aicorp.runtime.dispatcher import dispatch

    s, rid, _, bs = _factory_run(settings, [_plan("a"), _plan("b", deps=["T1"])])
    from aicorp.roles import tester as tester_role

    tester_role.record_task_prepare_failure(s, rid, "T1", "none")  # T1's tests exist
    cmd = dispatch(s, {"run_id": rid, "superstep": 0})
    nodes = sorted(send.node for send in cmd.goto)
    assert nodes.count("agent_turn") == 1 and "task_prepare" in nodes
    turn = next(send for send in cmd.goto if send.node == "agent_turn")
    assert turn.arg["agent_id"] == bs[0].id


def test_finished_board_goes_to_final_test(settings: Settings) -> None:
    from aicorp.runtime.dispatcher import dispatch

    s, rid, _, _ = _factory_run(settings, [_plan("a")])
    for e in _through_merge("T1"):
        s.store.events.emit(rid, e.type, SYSTEM, payload=e.payload)
    for a in s.store.list_agents(rid):  # nobody has work
        for m in s.store.unread_memos(a.id):
            s.store.mark_read(m.id, reader_id=a.id)
    from aicorp.roles import tester as tester_role

    tester_role.record_prepare_failure(s, rid, "skipped")
    cmd = dispatch(s, {"run_id": rid, "superstep": 0})
    assert cmd.goto == "tester_branch"
    assert s.store.get_run(rid).done_declared


def test_board_with_no_merged_task_fails_run(settings: Settings) -> None:
    from aicorp.runtime.dispatcher import dispatch

    s, rid, _, _ = _factory_run(settings, [_plan("a")])
    s.store.events.emit(rid, EventType.TASK_FAILED, SYSTEM, payload={"task_id": "T1",
                                                                      "reason": "x"})
    for a in s.store.list_agents(rid):
        for m in s.store.unread_memos(a.id):
            s.store.mark_read(m.id, reader_id=a.id)
    from aicorp.roles import tester as tester_role

    tester_role.record_prepare_failure(s, rid, "skipped")
    cmd = dispatch(s, {"run_id": rid, "superstep": 0})
    assert cmd.goto == "finish"
    run = s.store.get_run(rid)
    assert (run.status, run.failure_reason) == ("failed", "no_task_passed")


def test_dispatch_sends_reviews(settings: Settings) -> None:
    from aicorp.runtime.dispatcher import dispatch

    s, rid, _, _ = _factory_run(settings, [_plan("a")])
    for e in _through_merge("T1")[:3]:
        s.store.events.emit(rid, e.type, SYSTEM, payload=e.payload)
    cmd = dispatch(s, {"run_id": rid, "superstep": 0})
    assert [x.arg["task_id"] for x in cmd.goto if x.node == "task_review"] == ["T1"]
