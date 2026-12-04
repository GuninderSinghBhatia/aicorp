"""Tasks mode: the task board (pure derivation) and the task tools."""

from __future__ import annotations

from aicorp.config import Settings
from aicorp.models.events import Event, EventType
from aicorp.models.org import SYSTEM, AgentSpec, OrgProposal, RoleProposal, TaskPlan
from aicorp.models.run import Run
from aicorp.runtime import modes
from aicorp.runtime import tasks as tasks_mod
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.services import Services, build_services
from aicorp.tools.base import ToolContext


def _ev(type_: EventType, **payload: object) -> Event:
    return Event(run_id="R", company_id="R", type=type_, actor_id="x", payload=payload)


def test_board_lifecycle() -> None:
    evs = [
        _ev(EventType.TASK_ADDED, task_id="T1", title="a", spec="s", acceptance_criteria=["c"]),
        _ev(EventType.TASK_ADDED, task_id="T2", title="b", spec="s", acceptance_criteria=[]),
        _ev(EventType.TASK_ASSIGNED, task_id="T1", agent_id="A", agent_name="builder-1"),
        _ev(EventType.TASK_DONE, task_id="T1", agent_id="A", summary="ok", commit="c1"),
    ]
    board = {t.id: t for t in tasks_mod.task_board(evs, max_attempts=2)}
    assert board["T1"].status == "testing" and board["T1"].commit == "c1"
    assert board["T1"].assignee_name == "builder-1"
    assert board["T2"].status == "todo"
    evs.append(_ev(EventType.TASK_VERDICT, task_id="T1", passed=True, failures=[],
                   attempt=1, commit="c1"))
    assert tasks_mod.task_board(evs, max_attempts=2)[0].status == "passed"


def test_board_fail_then_retry_then_failed() -> None:
    evs = [
        _ev(EventType.TASK_ADDED, task_id="T1", title="a", spec="s", acceptance_criteria=[]),
        _ev(EventType.TASK_ASSIGNED, task_id="T1", agent_id="A", agent_name="b"),
        _ev(EventType.TASK_DONE, task_id="T1", agent_id="A", summary="", commit="c1"),
        _ev(EventType.TASK_VERDICT, task_id="T1", passed=False, failures=["x"], attempt=1,
            commit="c1"),
    ]
    [t] = tasks_mod.task_board(evs, max_attempts=2)
    assert (t.status, t.attempts, t.failures) == ("assigned", 1, ["x"])
    evs += [
        _ev(EventType.TASK_DONE, task_id="T1", agent_id="A", summary="", commit="c2"),
        _ev(EventType.TASK_VERDICT, task_id="T1", passed=False, failures=["y"], attempt=2,
            commit="c2"),
    ]
    [t] = tasks_mod.task_board(evs, max_attempts=2)
    assert (t.status, t.attempts) == ("failed", 2)
    assert tasks_mod.board_complete(tasks_mod.task_board(evs, max_attempts=2))


def _setup(settings: Settings) -> tuple[Services, str, AgentSpec, AgentSpec, AgentSpec]:
    s = build_services(settings, llm=FakeLLM())
    run = s.store.create_run(Run(goal="g", company_budget_usd=1.0))
    s.workspaces.create(run.id)
    modes.record_mode(s, run.id, modes.WorkMode(mode="tasks"))
    proposal = OrgProposal(
        roles=[RoleProposal(name="builder-1", role="builder", team="eng", system_prompt="b",
                            tools=[], budget_usd=0.1)],
        spec="s", acceptance_criteria=["c"],
        tasks=[TaskPlan(title="Add a slugify function", spec="slugify(text)",
                        acceptance_criteria=["lowercase", "dashes"])])
    s.store.approve_org(run.id, proposal, actor_id="owner")

    def agent(name: str, role: str, tools: list[str]) -> AgentSpec:
        spec = AgentSpec(run_id=run.id, name=name, role=role, team="eng", parent_id=None,
                         reports_to="owner", system_prompt="x", tools=tools,
                         model=settings.model_for_role(role), budget_usd=0.2, depth=1)
        return s.store.add_agent(spec, actor_id=SYSTEM)

    ceo = agent("ceo", "ceo", ["send_memo", "assign_task", "add_tasks"])
    b1 = agent("builder-1", "builder", ["send_memo", "write_file", "task_done"])
    b2 = agent("builder-2", "builder", ["send_memo", "write_file", "task_done"])
    tasks_mod.add_proposal_tasks(s, run.id, proposal, actor_id=ceo.id)
    return s, run.id, ceo, b1, b2


def _call(s: Services, run_id: str, agent: AgentSpec, name: str, args: dict) -> tuple[bool, str]:
    res = s.tools.execute(ToolContext(services=s, run_id=run_id, agent=agent), name, args)
    return res.ok, res.output


def test_add_proposal_tasks_is_idempotent(settings: Settings) -> None:
    s, run_id, ceo, _, _ = _setup(settings)
    proposal = s.store.get_run(run_id).approved_proposal
    tasks_mod.add_proposal_tasks(s, run_id, proposal, actor_id=ceo.id)
    assert [t.id for t in tasks_mod.board(s, run_id)] == ["T1"]


def test_assign_task_sends_memo(settings: Settings) -> None:
    s, run_id, ceo, b1, _ = _setup(settings)
    ok, out = _call(s, run_id, ceo, "assign_task", {"task_id": "T1", "agent": "builder-1"})
    assert ok, out
    [t] = tasks_mod.board(s, run_id)
    assert (t.status, t.assignee_id) == ("assigned", b1.id)
    [memo] = s.store.unread_memos(b1.id)
    assert memo.subject == "Task T1: Add a slugify function"
    assert "task_done" in memo.body and "lowercase" in memo.body


def test_task_done_wrong_assignee_denied(settings: Settings) -> None:
    s, run_id, ceo, b1, b2 = _setup(settings)
    _call(s, run_id, ceo, "assign_task", {"task_id": "T1", "agent": "builder-1"})
    ok, out = _call(s, run_id, b2, "task_done", {"task_id": "T1", "summary": "mine"})
    assert not ok and "assigned to builder-1" in out
    _call(s, run_id, b1, "write_file", {"path": "slug.py", "content": "x = 1\n"})
    ok, out = _call(s, run_id, b1, "task_done", {"task_id": "T1", "summary": "done"})
    assert ok, out
    [t] = tasks_mod.board(s, run_id)
    assert t.status == "testing" and t.commit


def test_task_done_unknown_id_denied(settings: Settings) -> None:
    s, run_id, _, b1, _ = _setup(settings)
    ok, out = _call(s, run_id, b1, "task_done", {"task_id": "T9", "summary": "x"})
    assert not ok and "unknown task" in out


def test_add_tasks_tool(settings: Settings) -> None:
    s, run_id, ceo, _, _ = _setup(settings)
    ok, out = _call(s, run_id, ceo, "add_tasks", {"tasks": [
        {"title": "Write README", "spec": "README.md", "acceptance_criteria": ["exists"]}]})
    assert ok and "T2" in out
    assert [t.title for t in tasks_mod.board(s, run_id)] == ["Add a slugify function",
                                                           "Write README"]


def test_tools_for_mode() -> None:
    wm = modes.WorkMode(mode="tasks")
    assert modes.tools_for_mode("ceo", ["send_memo", "declare_done"], wm) == [
        "send_memo", "assign_task", "add_tasks"]
    assert modes.tools_for_mode("builder", ["write_file"], wm) == ["write_file", "task_done"]
    assert modes.tools_for_mode("ceo", ["declare_done"], modes.WorkMode()) == ["declare_done"]
