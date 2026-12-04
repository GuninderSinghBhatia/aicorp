"""Tasks mode: the task board (docs/superpowers/specs/2026-12-04-work-modes-design.md §4).

The board is event-sourced: task.added / task.assigned / task.done / task.verdict /
task.failed. `task_board` derives it with no I/O, so the API, the graph and the UI (which
mirrors it in state.js) agree on every task's status:

    todo -> assigned -> testing -> passed
                ^          |
                +-- failed verdict (attempts left)     -> failed (out of attempts)
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from aicorp.models.events import Event, EventType
from aicorp.models.org import OrgProposal, TaskPlan

if TYPE_CHECKING:
    from aicorp.services import Services

TaskStatus = Literal["todo", "assigned", "testing", "passed", "failed"]
TASK_EVENTS = (EventType.TASK_ADDED, EventType.TASK_ASSIGNED, EventType.TASK_DONE,
               EventType.TASK_VERDICT, EventType.TASK_FAILED)
MAX_TASKS = 50  # per run


class Task(BaseModel):
    id: str
    title: str
    spec: str = ""
    acceptance_criteria: list[str] = Field(default_factory=list)
    status: TaskStatus = "todo"
    assignee_id: str | None = None
    assignee_name: str | None = None
    attempts: int = 0  # failed test verdicts so far
    commit: str | None = None  # the commit task_done recorded (what the tester tests)
    summary: str = ""
    failures: list[str] = Field(default_factory=list)


def task_board(events: Iterable[Event], max_attempts: int) -> list[Task]:
    """Pure: the board from task.* events in log order. A failed verdict sends the task
    back to its builder until `max_attempts` verdicts failed, then the task is failed."""
    tasks: dict[str, Task] = {}
    for e in events:
        p = e.payload or {}
        tid = str(p.get("task_id", ""))
        if e.type == EventType.TASK_ADDED:
            if tid and tid not in tasks:
                tasks[tid] = Task(id=tid, title=str(p.get("title", "")),
                                  spec=str(p.get("spec", "")),
                                  acceptance_criteria=[str(c) for c in
                                                       p.get("acceptance_criteria") or []])
            continue
        t = tasks.get(tid)
        if t is None or t.status in ("passed", "failed"):
            continue
        if e.type == EventType.TASK_ASSIGNED:
            t.assignee_id = str(p.get("agent_id") or "") or None
            t.assignee_name = str(p.get("agent_name") or "") or None
            t.status = "assigned"
        elif e.type == EventType.TASK_DONE and t.status == "assigned":
            t.status, t.commit, t.summary = "testing", p.get("commit"), str(p.get("summary", ""))
        elif e.type == EventType.TASK_VERDICT and t.status == "testing":
            if p.get("passed"):
                t.status, t.failures = "passed", []
            else:
                t.attempts += 1
                t.failures = [str(f) for f in p.get("failures") or []]
                t.status = "failed" if t.attempts >= max_attempts else "assigned"
        elif e.type == EventType.TASK_FAILED:
            t.status = "failed"
    return list(tasks.values())


def board_complete(board: list[Task]) -> bool:
    """Every task is finished (passed or failed), and there is at least one."""
    return bool(board) and all(t.status in ("passed", "failed") for t in board)


def max_attempts(services: Services) -> int:
    return 1 + int(services.settings.limits.max_tester_retries)


def board(services: Services, run_id: str) -> list[Task]:
    events = services.store.events.query(run_id, types=list(TASK_EVENTS))
    return task_board(events, max_attempts(services))


def get_task(services: Services, run_id: str, task_id: str) -> Task | None:
    return next((t for t in board(services, run_id) if t.id == task_id), None)


def add_task(services: Services, run_id: str, plan: TaskPlan, *, actor_id: str,
             added_by: str) -> str:
    """Emit task.added with the next id (T1, T2, ...); returns the id."""
    n = len(services.store.events.query(run_id, types=[EventType.TASK_ADDED]))
    if n >= MAX_TASKS:
        raise ValueError(f"a run holds at most {MAX_TASKS} tasks")
    tid = f"T{n + 1}"
    services.store.events.emit(run_id, EventType.TASK_ADDED, actor_id, payload={
        "task_id": tid, "title": plan.title.strip()[:200], "spec": plan.spec.strip()[:4000],
        "acceptance_criteria": [c.strip()[:500] for c in plan.acceptance_criteria][:8],
        "added_by": added_by})
    return tid


def add_proposal_tasks(services: Services, run_id: str, proposal: OrgProposal, *,
                       actor_id: str) -> None:
    """The approved proposal's tasks onto the board, once (idempotent on resume)."""
    added = services.store.events.query(run_id, types=[EventType.TASK_ADDED])
    if any(e.payload.get("added_by") == "proposal" for e in added):
        return
    for plan in proposal.tasks[:MAX_TASKS]:
        add_task(services, run_id, plan, actor_id=actor_id, added_by="proposal")


def tasks_brief(services: Services, run_id: str, goal: str) -> str:
    """The CEO's first memo in a tasks run: every task and how to hand them out."""
    lines = "\n".join(f"- {t.id}: {t.title}" for t in board(services, run_id))
    builders = [a.name for a in services.store.list_agents(run_id)
                if "task_done" in a.tools and a.status != "retired"]
    return (f"Goal: {goal}\n\nTasks:\n{lines}\n\nHand every task to a builder with "
            f"assign_task (task_id, agent). Builders: {', '.join(builders) or 'none'}. Give "
            "each builder one task at a time so they work in parallel; when a builder "
            "finishes and the tester passes it, assign the next one. The tester tests each "
            "task as soon as its builder calls task_done; a failed test goes back to the "
            "same builder. New tasks from the owner arrive as memos: add them with "
            "add_tasks, then assign them.")


def summary(board_: list[Task]) -> dict[str, int]:
    out = {s: 0 for s in ("todo", "assigned", "testing", "passed", "failed")}
    for t in board_:
        out[t.status] += 1
    return out
