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
from fnmatch import fnmatch
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from aicorp.models.events import Event, EventType
from aicorp.models.org import OrgProposal, TaskPlan

if TYPE_CHECKING:
    from aicorp.services import Services

TaskStatus = Literal["todo", "assigned", "testing", "reviewing", "merging", "passed",
                     "failed"]
TASK_EVENTS = (EventType.TASK_ADDED, EventType.TASK_ASSIGNED, EventType.TASK_DONE,
               EventType.TASK_VERDICT, EventType.TASK_FAILED, EventType.TASK_REVIEWED,
               EventType.TASK_MERGED, EventType.TASK_CONFLICT, EventType.TASK_ESCALATED,
               EventType.TASK_SPEC_UPDATED, EventType.TASK_MERGE_REQUESTED,
               EventType.TASK_MERGE_DECIDED)
# Software factory: a task counts against the worker pool in any of these.
IN_PROGRESS = ("assigned", "testing", "reviewing", "merging")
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
    # Software factory (docs/software-factory.md)
    depends_on: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    factory: bool = False  # passed tests -> reviewing -> merging -> passed
    reviews: list[dict] = Field(default_factory=list)  # the latest task.reviewed reviews
    merged_sha: str | None = None
    pr_number: int | None = None
    escalations: list[str] = Field(default_factory=list)  # levels reached: ceo, owner
    merge_requested: bool = False  # waiting for the owner's merge approval
    merge_approved: bool = False
    conflicts: int = 0  # merge conflicts so far; max_attempts of them fail the task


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
                                                       p.get("acceptance_criteria") or []],
                                  depends_on=[str(d) for d in p.get("depends_on") or []],
                                  files=[str(f) for f in p.get("files") or []],
                                  factory=bool(p.get("factory")))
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
                t.status, t.failures = ("reviewing" if t.factory else "passed"), []
            else:
                _fail_attempt(t, [str(f) for f in p.get("failures") or []], max_attempts)
        elif e.type == EventType.TASK_REVIEWED and t.status == "reviewing":
            t.reviews = [dict(r) for r in p.get("reviews") or []]
            if p.get("approved"):
                t.status = "merging"
                t.merge_requested = t.merge_approved = False
            else:
                _fail_attempt(t, _blockers(t.reviews), max_attempts)
        elif e.type == EventType.TASK_MERGED and t.status == "merging":
            t.status, t.merged_sha = "passed", p.get("sha")
            t.pr_number = p.get("pr_number")
        elif e.type == EventType.TASK_CONFLICT and t.status == "merging":
            t.status = "assigned"
            t.assignee_id = str(p.get("fixer_id") or "") or t.assignee_id
            t.assignee_name = str(p.get("fixer_name") or "") or t.assignee_name
            t.failures = [f"merge conflict: {f}" for f in p.get("files") or []]
            t.conflicts += 1  # not the builder's attempt, but a conflict that keeps
            if t.conflicts >= max_attempts:  # coming back must end, not loop forever
                t.status = "failed"
        elif e.type == EventType.TASK_MERGE_REQUESTED and t.status == "merging":
            t.merge_requested = True
        elif e.type == EventType.TASK_MERGE_DECIDED and t.status == "merging":
            t.merge_requested = False
            if p.get("approve"):
                t.merge_approved = True
            else:
                _fail_attempt(t, [f"owner: {p.get('note') or 'sent back'}"], max_attempts)
        elif e.type == EventType.TASK_ESCALATED:
            level = str(p.get("level", ""))
            if level and level not in t.escalations:
                t.escalations.append(level)
        elif e.type == EventType.TASK_SPEC_UPDATED:
            text = str(p.get("text", "")).strip()
            if text:
                t.spec = f"{t.spec}\n\n{text}" if t.spec else text
        elif e.type == EventType.TASK_FAILED:
            t.status = "failed"
    return list(tasks.values())


def _fail_attempt(t: Task, failures: list[str], max_attempts: int) -> None:
    t.attempts += 1
    t.failures = failures
    t.status = "failed" if t.attempts >= max_attempts else "assigned"


def _blockers(reviews: list[dict]) -> list[str]:
    out = []
    for r in reviews:
        for c in r.get("comments") or []:
            if c.get("severity") == "blocker":
                where = c.get("file") or ""
                if where and c.get("line"):
                    where = f"{where}:{c['line']}"
                out.append(f"review ({r.get('specialty', 'all')}): "
                           f"{where + ': ' if where else ''}{c.get('text', '')}")
    return out or ["review rejected the change"]


def _overlaps(a: str, b: str) -> bool:
    a, b = a.strip().lstrip("./"), b.strip().lstrip("./")
    return bool(a and b) and (a == b or fnmatch(a, b) or fnmatch(b, a))


def _busy_files(board: list[Task], task: Task) -> list[tuple[str, str]]:
    """(file of `task`, id of the in-progress task holding it)."""
    out = []
    for other in board:
        if other.id == task.id or other.status not in IN_PROGRESS:
            continue
        for f in task.files:
            if any(_overlaps(f, g) for g in other.files):
                out.append((f, other.id))
    return out


def blocked_reason(board: list[Task], task_id: str) -> str | None:
    """Why a todo task cannot start yet: an unfinished dependency or files another task
    in progress has claimed. None when it can start (or is not todo)."""
    by_id = {t.id: t for t in board}
    task = by_id.get(task_id)
    if task is None or task.status != "todo":
        return None
    waiting = [d for d in task.depends_on if by_id.get(d) is None
               or by_id[d].status != "passed"]
    if waiting:
        return f"waiting for {', '.join(waiting)}"
    busy = _busy_files(board, task)
    if busy:
        return "files busy: " + ", ".join(f"{f} ({tid})" for f, tid in busy)
    return None


def ready_tasks(board: list[Task]) -> list[Task]:
    """Todo tasks whose dependencies all passed and whose files no task in progress
    claims, in board order. Two ready tasks may still claim the same files: whoever
    assigns them takes one, then re-asks."""
    return [t for t in board if t.status == "todo" and blocked_reason(board, t.id) is None]


def validate_graph(plans: list[TaskPlan]) -> None:
    """Raise ValueError on an unknown dependency, a task depending on itself, or a cycle.
    Ids are T1, T2... by position."""
    ids = [f"T{i + 1}" for i in range(len(plans))]
    deps = {tid: [d.strip() for d in p.depends_on if d.strip()] for tid, p in zip(ids, plans)}
    for tid, ds in deps.items():
        for d in ds:
            if d == tid:
                raise ValueError(f"{tid} depends on itself")
            if d not in deps:
                raise ValueError(f"{tid} depends on unknown {d}")
    state: dict[str, int] = {}  # 1 visiting, 2 done

    def visit(tid: str, path: list[str]) -> None:
        if state.get(tid) == 2:
            return
        if state.get(tid) == 1:
            cycle = path[path.index(tid):] + [tid]
            raise ValueError("cycle: " + " -> ".join(cycle))
        state[tid] = 1
        for d in deps[tid]:
            visit(d, [*path, tid])
        state[tid] = 2

    for tid in ids:
        visit(tid, [])


def board_complete(board: list[Task]) -> bool:
    """Every task is finished (passed or failed), and there is at least one."""
    return bool(board) and all(t.status in ("passed", "failed") for t in board)


def max_attempts(services: Services, run_id: str | None = None) -> int:
    """Failed verdicts (or rejected reviews) a task may have before it fails. Factory
    runs allow `factory_max_fixes` fixes after the first attempt."""
    if run_id is not None:
        from aicorp.runtime import factory

        if factory.is_factory(services, run_id):
            return 1 + int(services.settings.factory_max_fixes)
    return 1 + int(services.settings.limits.max_tester_retries)


def board(services: Services, run_id: str) -> list[Task]:
    events = services.store.events.query(run_id, types=list(TASK_EVENTS))
    return task_board(events, max_attempts(services, run_id))


def get_task(services: Services, run_id: str, task_id: str) -> Task | None:
    return next((t for t in board(services, run_id) if t.id == task_id), None)


def add_task(services: Services, run_id: str, plan: TaskPlan, *, actor_id: str,
             added_by: str, factory: bool = False) -> str:
    """Emit task.added with the next id (T1, T2, ...); returns the id."""
    n = len(services.store.events.query(run_id, types=[EventType.TASK_ADDED]))
    if n >= MAX_TASKS:
        raise ValueError(f"a run holds at most {MAX_TASKS} tasks")
    tid = f"T{n + 1}"
    services.store.events.emit(run_id, EventType.TASK_ADDED, actor_id, payload={
        "task_id": tid, "title": plan.title.strip()[:200], "spec": plan.spec.strip()[:4000],
        "acceptance_criteria": [c.strip()[:500] for c in plan.acceptance_criteria][:8],
        "depends_on": [d.strip()[:10] for d in plan.depends_on if d.strip()][:20],
        "files": [f.strip()[:200] for f in plan.files if f.strip()][:20],
        "factory": bool(factory), "added_by": added_by})
    return tid


def add_proposal_tasks(services: Services, run_id: str, proposal: OrgProposal, *,
                       actor_id: str, factory: bool = False) -> None:
    """The approved proposal's tasks onto the board, once (idempotent on resume)."""
    added = services.store.events.query(run_id, types=[EventType.TASK_ADDED])
    if any(e.payload.get("added_by") == "proposal" for e in added):
        return
    for plan in proposal.tasks[:MAX_TASKS]:
        add_task(services, run_id, plan, actor_id=actor_id, added_by="proposal",
                 factory=factory)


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
    out = {s: 0 for s in ("todo", "assigned", "testing", "reviewing", "merging", "passed",
                          "failed")}
    for t in board_:
        out[t.status] += 1
    return out
