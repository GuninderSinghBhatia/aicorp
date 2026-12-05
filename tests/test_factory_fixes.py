"""Software factory: fixes from the final whole-branch review (ledger "Final:" lines)."""

from __future__ import annotations

from pathlib import Path

from aicorp.config import Settings
from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM
from aicorp.runtime import factory
from aicorp.runtime import tasks as tasks_mod
from aicorp.runtime.company import Company
from aicorp.services import build_services
from aicorp.tools.base import ToolContext
from tests.test_factory_graph import PROPOSAL, _Scripted, _settings, _triage
from tests.test_factory_merge import _build, _plans, _run


def _ceo_ctx(s, rid, a):  # noqa: ANN001, ANN202
    from aicorp.models.org import AgentSpec

    planner = s.store.add_agent(AgentSpec(
        run_id=rid, name="planner", role="ceo", team="e", parent_id=None, reports_to="owner",
        system_prompt="x", tools=["add_tasks"], model=a["ceo"].model, budget_usd=0.5,
        depth=1), actor_id=SYSTEM)
    return ToolContext(services=s, run_id=rid, agent=planner)


# C1: tasks the CEO adds mid-run go through review and merge like planned ones.
def test_add_tasks_in_factory_run_are_factory_tasks(settings: Settings) -> None:
    s, rid, a = _run(settings, _plans(1))
    res = s.tools.execute(_ceo_ctx(s, rid, a), "add_tasks", {"tasks": [
        {"title": "split", "spec": "part of T1", "acceptance_criteria": ["c"]}]})
    assert res.ok, res.output
    t = tasks_mod.get_task(s, rid, "T2")
    assert t is not None and t.factory


# I2: add_tasks refuses a dependency that is not on the board (it would wait forever).
def test_add_tasks_refuses_unknown_dependency(settings: Settings) -> None:
    s, rid, a = _run(settings, _plans(1))
    ctx = _ceo_ctx(s, rid, a)
    res = s.tools.execute(ctx, "add_tasks", {"tasks": [
        {"title": "x", "spec": "s", "acceptance_criteria": ["c"], "depends_on": ["T99"]}]})
    assert not res.ok and "T99" in res.output
    assert tasks_mod.get_task(s, rid, "T2") is None
    ok = s.tools.execute(ctx, "add_tasks", {"tasks": [
        {"title": "y", "spec": "s", "acceptance_criteria": ["c"], "depends_on": ["T1"]}]})
    assert ok.ok, ok.output


# I2: a plan with a cycle on both CEO attempts fails the run; it is never proposed.
def test_cyclic_plan_on_both_attempts_is_not_proposed(tmp_path: Path) -> None:
    cyclic = {**PROPOSAL, "tasks": [
        {**PROPOSAL["tasks"][0], "depends_on": ["T2"]},
        {**PROPOSAL["tasks"][1], "depends_on": ["T1"]}]}
    svc = build_services(_settings(tmp_path), llm=_Scripted(
        {"aicorp_triage": _triage("medium"), "propose_org": cyclic}))
    import aicorp.runtime.llm_router as llm_router

    svc.llm.replies[llm_router.TRIAGE_TOOL] = _triage("medium")
    company = Company(svc)
    try:
        report = company.start("A habit tracker", budget_usd=10.0)
    finally:
        company.close()
    run = svc.store.get_run(report.run_id)
    assert run.status == "failed" and run.failure_reason == "invalid_proposal"
    assert not svc.store.events.query(report.run_id, types=[EventType.ORG_PROPOSED])


# I3: what merges is the commit that was tested and reviewed, not later edits.
def test_merge_uses_the_tested_commit(settings: Settings) -> None:
    s, rid, a = _run(settings, _plans(1))
    _build(s, rid, a["b1"], "T1", {"a.py": "x = 1\n"})
    # The builder edits its worktree again after handing over (e.g. after a CEO memo).
    ctx = ToolContext(services=s, run_id=rid, agent=a["b1"])
    assert s.tools.execute(ctx, "write_file", {"path": "a.py", "content": "x = 2\n"}).ok
    assert s.tools.execute(ctx, "write_file", {"path": "b.py", "content": "y = 1\n"}).ok
    rep = factory.merge_task(s, rid, "T1")
    assert rep.merged
    root = s.workspaces.get(rid).root
    assert (root / "a.py").read_text() == "x = 1\n"
    assert not (root / "b.py").exists()


# I4: markers in a file the task did not change do not block its merge.
def test_markers_elsewhere_in_main_do_not_block(settings: Settings) -> None:
    s, rid, a = _run(settings, _plans(2))
    fixture = "<<<<<<< ours\nx\n=======\ny\n>>>>>>> theirs\n"
    main = s.workspaces.get(rid)
    main.write_text("docs/merge-example.txt", fixture)
    main.commit("a fixture about merges", author="owner")
    # The task branch takes main in (so the fixture is in its tree) but does not change it.
    assert factory.task_workspace(s, rid, "T1").merge_into_worktree("main") == []
    _build(s, rid, a["b1"], "T1", {"a.py": "x = 1\n"})
    assert factory.merge_task(s, rid, "T1").merged


# I4: a conflict that keeps coming back ends the task instead of looping forever.
def test_repeated_conflicts_fail_the_task(settings: Settings) -> None:
    from tests.test_factory_board import _add, _board, _ev, _through_merge

    evs = [_add("T1")] + _through_merge("T1")[:4]
    conflict = _ev(EventType.TASK_CONFLICT, task_id="T1", files=["a.py"], fixer_id="F",
                   fixer_name="fixer")
    back = [_ev(EventType.TASK_DONE, task_id="T1", agent_id="F", summary="", commit="c2"),
            _ev(EventType.TASK_VERDICT, task_id="T1", passed=True, failures=[], attempt=1),
            _ev(EventType.TASK_REVIEWED, task_id="T1", approved=True, reviews=[], attempt=1)]
    evs += [conflict, *back, conflict, *back]
    assert _board(evs, max_attempts=3)["T1"].status == "merging"
    evs += [conflict]
    t = _board(evs, max_attempts=3)["T1"]
    assert t.status == "failed"
    assert any("merge conflict" in f for f in t.failures)


# I5: a review that could not run raises an alert the owner sees.
def test_skipped_review_raises_alert(settings: Settings) -> None:
    from tests.test_factory_review import _Reviews, _reviewing

    s, rid, _, _ = _reviewing(settings, _Reviews(None), size="medium")
    from aicorp.roles import reviewers

    reviewers.review_task(s, rid, "T1")
    alerts = [e.payload for e in s.store.events.query(rid, types=[EventType.ALERT_RAISED])]
    assert any(p.get("kind") == "review_skipped" and p.get("task_id") == "T1" for p in alerts)
