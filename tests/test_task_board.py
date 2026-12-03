"""Shared task board (2026-12-03): bus/board.py, tools/task_tools.py, the replay fold, the
turn prompt and HR moving a retired agent's open tasks."""

from __future__ import annotations

from typing import Any

import pytest

from aicorp.bus import board, replay
from aicorp.config import FAKE_MODEL
from aicorp.errors import ToolDenied
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run
from aicorp.roles.prompts import build_turn_messages
from aicorp.tools.base import ROLE_TOOLS, ToolContext, allowed_tools, with_board_tool
from aicorp.tools.task_tools import UPDATE_TASK, UpdateTaskArgs
from tests.fakes import InMemoryStore
from tests.test_runtime import Harness, _happy_scripts, h  # noqa: F401 - `h` is a fixture


class Co:
    def __init__(self) -> None:
        self.store = InMemoryStore()
        self.run = self.store.create_run(Run(goal="g", company_budget_usd=1.0))
        self.ceo = self.add("ceo", "ceo", reports_to="owner")
        self.builder = self.add("builder", "builder", reports_to=self.ceo.id)
        self.planner = self.add("planner", "planner", reports_to=self.ceo.id)
        self.tester = self.add("tester", "tester", reports_to="owner", protected=True)

    def add(self, name: str, role: str, *, reports_to: str, protected: bool = False) -> AgentSpec:
        return self.store.add_agent(AgentSpec(
            run_id=self.run.id, name=name, role=role, team="eng",
            parent_id=None if reports_to == "owner" else reports_to, reports_to=reports_to,
            system_prompt="x", tools=with_board_tool(list(ROLE_TOOLS.get(role, []))),
            model=FAKE_MODEL, budget_usd=0.2, depth=0 if reports_to == "owner" else 1,
            protected=protected), actor_id="system")

    def task(self, frm: AgentSpec, to: AgentSpec, subject: str = "build it",
             kind: str = "task") -> Memo:
        return self.store.send_memo(Memo(run_id=self.run.id, kind=kind, from_id=frm.id,
                                         to_id=to.id, subject=subject, body="please"))

    def update(self, who: AgentSpec, **args: Any) -> str:
        ctx = ToolContext(services=self, run_id=self.run.id, agent=who)  # type: ignore[arg-type]
        return UPDATE_TASK.handler(ctx, UpdateTaskArgs(**args))

    def tasks(self) -> list[replay.TaskView]:
        return board.tasks(self.store, self.run.id)


@pytest.fixture
def co() -> Co:
    return Co()


# ---- folding -----------------------------------------------------------------------------


def test_task_memo_is_a_task_and_reading_starts_it(co: Co) -> None:
    memo = co.task(co.ceo, co.builder)
    co.task(co.ceo, co.builder, "fyi", kind="status")  # not a task
    [t] = co.tasks()
    assert (t.id, t.title, t.owner_id, t.created_by, t.status) == (
        memo.id, "build it", co.builder.id, co.ceo.id, "todo")
    co.store.mark_read(memo.id, reader_id=co.builder.id)
    assert co.tasks()[0].status == "in_progress"


def test_task_memo_to_a_protected_agent_is_not_a_task(co: Co) -> None:
    co.task(co.ceo, co.tester)
    assert co.tasks() == []


def test_snapshot_carries_the_board(co: Co) -> None:
    co.task(co.ceo, co.builder)
    snap = replay.snapshot(co.store.events.query(co.run.id))
    assert [t.title for t in snap.tasks] == ["build it"]
    assert list(snap.model_dump())[-3:] == ["tasks", "last_seq", "event_count"]


# ---- update_task ----------------------------------------------------------------------------


def test_owner_marks_done_with_a_note(co: Co) -> None:
    memo = co.task(co.ceo, co.builder)
    out = co.update(co.builder, task_id=memo.id, status="done", note="shipped in app.py")
    assert "done" in out
    [t] = co.tasks()
    assert (t.status, t.note) == ("done", "shipped in app.py")
    [ev] = co.store.events.query(co.run.id, types=[EventType.TASK_UPDATED])
    assert ev.actor_id == co.builder.id and ev.target_id == co.builder.id


def test_assigner_can_hand_the_task_on_but_the_owner_cannot(co: Co) -> None:
    memo = co.task(co.ceo, co.builder)
    with pytest.raises(ToolDenied, match="only whoever assigned"):
        co.update(co.builder, task_id=memo.id, owner="planner")
    co.update(co.ceo, task_id=memo.id, owner="planner", note="builder is busy")
    assert co.tasks()[0].owner_id == co.planner.id


@pytest.mark.parametrize("args,match", [
    ({"task_id": "nope", "status": "done"}, "unknown task"),
    ({"status": "done"}, "only the task's owner"),  # the planner is not involved
    ({}, "nothing to change"),
])
def test_refusals(co: Co, args: dict[str, Any], match: str) -> None:
    memo = co.task(co.ceo, co.builder)
    who = co.planner if args.get("status") and "task_id" not in args else co.builder
    with pytest.raises(ToolDenied, match=match):
        co.update(who, **{"task_id": memo.id, **args})


def test_cannot_hand_to_a_protected_or_unknown_agent(co: Co) -> None:
    memo = co.task(co.ceo, co.builder)
    for name in ("tester", "ghost"):
        with pytest.raises(ToolDenied, match="not an active colleague"):
            co.update(co.ceo, task_id=memo.id, owner=name)


def test_reassign_open_moves_tasks_to_the_manager(co: Co) -> None:
    open_one = co.task(co.ceo, co.builder, "a")
    done_one = co.task(co.ceo, co.builder, "b")
    co.update(co.builder, task_id=done_one.id, status="done")
    assert board.reassign_open(co.store, co.builder, actor_id="hr", reason="retired") == 1
    tasks = {t.id: t for t in co.tasks()}
    assert tasks[open_one.id].owner_id == co.ceo.id and tasks[open_one.id].status == "todo"
    assert tasks[done_one.id].owner_id == co.builder.id  # finished work stays credited


# ---- tools and prompts ---------------------------------------------------------------------


def test_every_memo_sending_role_gets_update_task() -> None:
    for role, tools in ROLE_TOOLS.items():
        assert ("update_task" in allowed_tools(role)) == ("send_memo" in tools), role


def test_prompt_shows_my_tasks_and_the_rule(co: Co) -> None:
    memo = co.task(co.ceo, co.builder)
    co.task(co.ceo, co.planner, "write the plan")
    msgs = build_turn_messages(co.builder, co.run, [], [], 0.1,
                               roster=co.store.list_agents(co.run.id), board=co.tasks())
    system, human = str(msgs[0].content), str(msgs[1].content)
    assert "update_task" in system and "task board" in system.lower()
    assert f"task_id {memo.id}" in human and "write the plan" in human
    assert "build it" not in system  # agent-written titles stay out of the system message
    # without a board (older callers) nothing changes
    plain = build_turn_messages(co.builder, co.run, [], [], 0.1,
                                roster=co.store.list_agents(co.run.id))
    assert "Task board" not in str(plain[1].content)


# ---- a whole run ---------------------------------------------------------------------------


def test_a_run_fills_the_board(h: Harness) -> None:
    _happy_scripts(h)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    assert company.approve(run_id).status == "finished"
    tasks = board.tasks(h.store, run_id)
    names = {a.id: a.name for a in h.store.list_agents(run_id)}
    # the owner's "Deliver" task for the CEO, then the CEO's task for the builder
    assert [(names[t.owner_id], t.status) for t in tasks][:2] == [
        ("ceo", "in_progress"), ("builder", "in_progress")]
