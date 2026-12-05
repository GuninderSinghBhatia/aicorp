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
        s.store.events.emit(rid, EventType.LLM_CALL, agent.id, payload={"model": "fake"})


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
