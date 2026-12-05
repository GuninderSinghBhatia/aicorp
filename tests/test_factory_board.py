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
