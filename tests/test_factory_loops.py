"""Software factory Task 9: repeat detector, turn cap, escalation builder -> CEO -> owner."""

from __future__ import annotations

from aicorp.config import Settings
from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM, AgentSpec, OrgProposal, RoleProposal, TaskPlan
from aicorp.models.run import Run
from aicorp.runtime import factory
from aicorp.runtime import tasks as tasks_mod
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.services import Services, build_services


def _run(settings: Settings) -> tuple[Services, str, dict[str, AgentSpec]]:
    settings.factory_max_fixes = 5
    s = build_services(settings, llm=FakeLLM())
    run = s.store.create_run(Run(goal="g", company_budget_usd=5.0))
    s.workspaces.create(run.id)
    factory.mark(s, run.id, "medium")
    plans = [TaskPlan(title="t", spec="s", acceptance_criteria=["c"])]
    proposal = OrgProposal(roles=[RoleProposal(name="b", role="builder", team="e",
                                               system_prompt="b", tools=[], budget_usd=0.1)],
                           spec="s", acceptance_criteria=["c"], tasks=plans)
    s.store.approve_org(run.id, proposal, actor_id="owner")

    def agent(name: str, role: str, tools: list[str]) -> AgentSpec:
        return s.store.add_agent(AgentSpec(
            run_id=run.id, name=name, role=role, team="e", parent_id=None, reports_to="owner",
            system_prompt="x", tools=tools, model=settings.model_for_role(role),
            budget_usd=0.5, depth=1), actor_id=SYSTEM)

    agents = {"ceo": agent("ceo", "ceo", ["send_memo"]),
              "b1": agent("builder-1", "builder", ["write_file", "task_done"])}
    tasks_mod.add_proposal_tasks(s, run.id, proposal, actor_id=agents["ceo"].id, factory=True)
    factory.auto_assign(s, run.id)
    return s, run.id, agents


def _fail(s: Services, rid: str, failures: list[str]) -> None:
    t = tasks_mod.get_task(s, rid, "T1")
    s.store.events.emit(rid, EventType.TASK_DONE, t.assignee_id, payload={
        "task_id": "T1", "agent_id": t.assignee_id, "summary": "", "commit": "c"})
    s.store.events.emit(rid, EventType.TASK_VERDICT, SYSTEM, payload={
        "task_id": "T1", "passed": False, "failures": failures, "attempt": t.attempts + 1,
        "commit": "c"})


def _turns(s: Services, rid: str, agent: AgentSpec, n: int) -> None:
    for _ in range(n):
        s.store.events.emit(rid, EventType.SPAN_STARTED, agent.id, payload={"name": "agent_turn"})


def test_fingerprint_ignores_line_numbers() -> None:
    a = factory.fingerprint(["tests/test_a.py:12: assert 3 == 4", "err at 0xdeadbeef1"])
    b = factory.fingerprint(["err at 0xabc12345f", "tests/test_a.py:40: assert 5 == 6"])
    assert a == b and len(a) == 12
    assert a != factory.fingerprint(["tests/test_b.py:12: assert 3 == 4"])


def test_same_failure_twice_escalates_to_ceo(settings: Settings) -> None:
    s, rid, a = _run(settings)
    _fail(s, rid, ["test_x.py:3: boom"])
    assert factory.check_loops(s, rid) == []
    _fail(s, rid, ["test_x.py:9: boom"])
    assert factory.check_loops(s, rid) == ["T1"]
    [e] = s.store.events.query(rid, types=[EventType.TASK_ESCALATED])
    assert e.payload["level"] == "ceo"
    memo = s.store.unread_memos(a["ceo"].id)[-1]
    assert "T1" in memo.body and "boom" in memo.body and "assign_task" in memo.body


def test_different_failures_do_not_escalate(settings: Settings) -> None:
    s, rid, _ = _run(settings)
    _fail(s, rid, ["a fails"])
    _fail(s, rid, ["b fails"])
    assert factory.check_loops(s, rid) == []


def test_escalation_fires_once_per_level(settings: Settings) -> None:
    s, rid, _ = _run(settings)
    _fail(s, rid, ["boom"])
    _fail(s, rid, ["boom"])
    assert factory.check_loops(s, rid) == ["T1"]
    assert factory.check_loops(s, rid) == []
    assert len(s.store.events.query(rid, types=[EventType.TASK_ESCALATED])) == 1


def test_repeat_after_ceo_escalates_to_owner(settings: Settings) -> None:
    s, rid, _ = _run(settings)
    _fail(s, rid, ["boom"])
    _fail(s, rid, ["boom"])
    factory.check_loops(s, rid)
    _fail(s, rid, ["boom"])
    assert factory.check_loops(s, rid) == ["T1"]
    levels = [e.payload["level"] for e in s.store.events.query(
        rid, types=[EventType.TASK_ESCALATED])]
    assert levels == ["ceo", "owner"]
    alerts = s.store.events.query(rid, types=[EventType.ALERT_RAISED])
    assert alerts and alerts[-1].payload["kind"] == "task_escalated"
    assert tasks_mod.get_task(s, rid, "T1").escalations == ["ceo", "owner"]
    # Nothing above the owner.
    _fail(s, rid, ["boom"])
    assert factory.check_loops(s, rid) == []


def test_turn_cap_escalates(settings: Settings) -> None:
    settings.factory_max_turns_per_task = 3
    s, rid, a = _run(settings)
    _turns(s, rid, a["b1"], 3)
    assert factory.check_loops(s, rid) == []
    _turns(s, rid, a["b1"], 1)
    assert factory.check_loops(s, rid) == ["T1"]
    assert factory.check_loops(s, rid) == []
    _turns(s, rid, a["b1"], 4)  # another cap's worth after the CEO heard
    assert factory.check_loops(s, rid) == ["T1"]


def test_task_memo_has_stop_rules(settings: Settings) -> None:
    s, rid, a = _run(settings)
    body = s.store.unread_memos(a["b1"].id)[-1].body
    assert "Stop and hand off when" in body and "ask_question" in body


def test_dispatch_checks_loops(settings: Settings) -> None:
    from aicorp.runtime.dispatcher import dispatch

    s, rid, _ = _run(settings)
    _fail(s, rid, ["boom"])
    _fail(s, rid, ["boom"])
    dispatch(s, {"run_id": rid, "superstep": 0})
    assert s.store.events.query(rid, types=[EventType.TASK_ESCALATED])


# -- Task 11: failure tags and lessons for builders --

def _tags(s: Services, rid: str) -> list[str]:
    return factory.failure_tags(s, rid, "T1")


def test_failure_tags_stuck_loop(settings: Settings) -> None:
    s, rid, _ = _run(settings)
    _fail(s, rid, ["boom"])
    _fail(s, rid, ["boom"])
    factory.check_loops(s, rid)
    assert "stuck_loop" in _tags(s, rid)


def test_failure_tags_missing_package_and_build(settings: Settings) -> None:
    s, rid, _ = _run(settings)
    _fail(s, rid, ["package does not exist: pypi:fakepkg",
                   "build check failed: compileall exited with code 1"])
    assert {"missing_package", "build_broken"} <= set(_tags(s, rid))


def test_failure_tags_weak_test(settings: Settings) -> None:
    s, rid, _ = _run(settings)
    _fail(s, rid, ["hidden acceptance tests failed: 2"])
    assert "weak_test" in _tags(s, rid)


def test_failure_tags_review_and_spec(settings: Settings) -> None:
    s, rid, _ = _run(settings)
    t = tasks_mod.get_task(s, rid, "T1")
    for type_, payload in (
            (EventType.TASK_DONE, {"agent_id": t.assignee_id, "summary": "", "commit": "c"}),
            (EventType.TASK_VERDICT, {"passed": True, "failures": [], "attempt": 1}),
            (EventType.TASK_REVIEWED, {"approved": False, "attempt": 1, "reviews": [
                {"specialty": "all", "approved": False, "comments": [
                    {"file": "a.py", "severity": "blocker",
                     "text": "acceptance criterion 2 is not met"}]}]}),
            (EventType.TASK_SPEC_UPDATED, {"text": "use UTC"}),
            (EventType.TASK_CONFLICT, {"files": ["a.py"]})):
        s.store.events.emit(rid, type_, SYSTEM, payload={"task_id": "T1", **payload})
    assert {"review_rejected", "spec_ignored", "wrong_assumption",
            "merge_conflict"} <= set(_tags(s, rid))
    assert all(tag in factory.FAILURE_TAGS for tag in _tags(s, rid))


def test_no_tags_for_a_clean_task(settings: Settings) -> None:
    s, rid, _ = _run(settings)
    assert _tags(s, rid) == []


def test_lessons_prompt_gets_tag_counts(settings: Settings) -> None:
    from aicorp.roles import handbook

    s, rid, _ = _run(settings)
    _fail(s, rid, ["package does not exist: pypi:fakepkg"])
    facts = handbook._facts(s, s.store.get_run(rid))
    assert facts["factory"]["failure_tags"] == {"missing_package": 1}


def test_builder_lessons_written_and_read(settings: Settings) -> None:
    import json

    from aicorp.roles import handbook
    from aicorp.runtime.fake_llm import text

    llm = FakeLLM()
    llm.add(handbook.HANDBOOK_IDENTITY, text(json.dumps({
        "lessons": ["Plan the data model as the first task of the board."],
        "builder_lessons": ["Check a package exists on PyPI before importing it."]})))
    settings.factory_max_fixes = 5
    s = build_services(settings, llm=llm)
    run = s.store.create_run(Run(goal="todo app", company_budget_usd=5.0))
    s.workspaces.create(run.id)
    factory.mark(s, run.id, "medium")
    proposal = OrgProposal(roles=[RoleProposal(name="b", role="builder", team="e",
                                               system_prompt="b", tools=[], budget_usd=0.1)],
                           spec="s", acceptance_criteria=["c"],
                           tasks=[TaskPlan(title="t", spec="s", acceptance_criteria=["c"])])
    s.store.approve_org(run.id, proposal, actor_id="owner")
    s.store.add_agent(AgentSpec(run_id=run.id, name="hr", role="hr", team="hr",
                                parent_id=None, reports_to="owner", system_prompt="hr",
                                tools=[], model="fake:x", budget_usd=0.5, depth=1),
                      actor_id=SYSTEM)
    handbook.write_lessons(s, run.id)
    assert handbook.lessons_for(s, "todo app", "", audience="builder") == [
        "Check a package exists on PyPI before importing it."]
    assert handbook.lessons_for(s, "todo app", "") == [
        "Plan the data model as the first task of the board."]


def test_llm_calls_inside_one_turn_are_not_turns(settings: Settings) -> None:
    settings.factory_max_turns_per_task = 3
    s, rid, a = _run(settings)
    for _ in range(10):  # one long tool loop
        s.store.events.emit(rid, EventType.LLM_CALL, a["b1"].id, payload={"model": "fake"})
    assert factory.check_loops(s, rid) == []
