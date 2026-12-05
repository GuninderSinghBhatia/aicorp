"""Software factory (docs/software-factory.md).

Medium and large coding projects run as a factory: the CEO plans a task graph (with
dependencies and file claims), code hands ready tasks to builders, each task is built on
its own git branch and worktree, tested, reviewed and merged. Small runs keep the
one-builder path. A run is a factory run when its log has a `run.factory` event (written
once by ceo_plan), so every later step asks `is_factory` instead of re-deciding.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel

from aicorp.models.events import EventType
from aicorp.models.handoffs import TaskHandoff
from aicorp.models.memos import Memo
from aicorp.models.org import SYSTEM, AgentSpec

if TYPE_CHECKING:
    from aicorp.runtime.modes import WorkMode
    from aicorp.runtime.tasks import Task
    from aicorp.services import Services
    from aicorp.workspace.manager import Workspace

FACTORY_PLAN_RULES = (
    "Split the work into 2-12 tasks a single engineer can each finish in one sitting.\n"
    "Each task: a title, a spec precise enough to test, acceptance criteria, depends_on "
    "(ids T1, T2... by position in your list; only real dependencies) and files (the paths "
    "or globs it will change).\n"
    "Tasks that share files must depend on each other. Put shared foundations (project "
    "setup, data model) first."
)


def decide(services: Services, size: str | None, wm: WorkMode) -> bool:
    """Should this run work as a factory? Only one-shot code projects can; the setting
    `factory` is auto (medium and large jobs), on (every such run, also untriaged fake
    model runs) or off."""
    setting = str(getattr(services.settings, "factory", "auto") or "auto").lower()
    if setting == "off" or wm.mode != "project" or wm.style != "one_shot":
        return False
    if setting == "on":
        return True
    return size in ("medium", "large")


def mark(services: Services, run_id: str, size: str | None) -> None:
    if not is_factory(services, run_id):
        services.store.events.emit(run_id, EventType.RUN_FACTORY, SYSTEM,
                                   payload={"size": size or "untriaged"})


def is_factory(services: Services, run_id: str) -> bool:
    return bool(services.store.events.query(run_id, types=[EventType.RUN_FACTORY]))


def task_workspace(services: Services, run_id: str, task_id: str) -> Workspace:
    """The task's own worktree on branch task/<task_id> (created on first use)."""
    return services.workspaces.task_workspace(run_id, task_id)


def agent_task(services: Services, run_id: str, agent_id: str) -> Task | None:
    """The factory task this agent is working on (building first, then one waiting for
    its test, review or merge), or None."""
    from aicorp.runtime import tasks as tasks_mod

    mine = [t for t in tasks_mod.board(services, run_id)
            if t.assignee_id == agent_id and t.status in tasks_mod.IN_PROGRESS]
    mine.sort(key=lambda t: t.status != "assigned")
    return mine[0] if mine else None


def workspace_for(services: Services, run_id: str, agent_id: str) -> Workspace:
    """Where this agent works: its task's worktree in a factory run, else the project."""
    if is_factory(services, run_id):
        task = agent_task(services, run_id, agent_id)
        if task is not None:
            return task_workspace(services, run_id, task.id)
    return services.workspaces.get(run_id)


STOP_RULES = ("Stop and hand off when: your tests pass (call task_done), you are blocked "
              "(ask the CEO), or you have tried the same fix twice.")


def task_memo_body(task: Task, *, branch: str, note: str = "", by: str = "") -> str:
    criteria = "\n".join(f"- {c}" for c in task.acceptance_criteria) or "- (none given)"
    files = ", ".join(task.files) or "(not listed: keep to this task's scope)"
    body = (f"Task {task.id}: {task.title}\n\n{task.spec}\n\nAcceptance criteria:\n{criteria}"
            f"\n\nYou are on branch {branch} in your own copy of the project; only change "
            f"this task's files: {files}. Build it with tests and run them, then call "
            f"task_done(task_id=\"{task.id}\", summary=...). The independent tester tests "
            f"it, reviewers check the change, and the factory merges it.\n\n{STOP_RULES}")
    if note.strip():
        body += f"\n\nNote from {by or 'the CEO'}: {note.strip()}"
    return body


def _busy_builders(board: list[Task]) -> set[str]:
    from aicorp.runtime import tasks as tasks_mod

    return {t.assignee_id for t in board if t.status in tasks_mod.IN_PROGRESS
            and t.assignee_id}


def assign(services: Services, run_id: str, task: Task, target: AgentSpec, *,
           by: AgentSpec | None = None, note: str = "") -> None:
    """Give `task` to `target`: a todo task only when it is ready and the worker pool has
    room; a task already being built can be handed to another builder (the branch and
    its work stay). Creates the worktree and sends the task memo. ValueError says why
    not."""
    from aicorp.runtime import tasks as tasks_mod

    board = tasks_mod.board(services, run_id)
    if task.status == "todo":
        reason = tasks_mod.blocked_reason(board, task.id)
        if reason:
            raise ValueError(f"task {task.id} cannot start yet: {reason}")
        busy = sum(1 for t in board if t.status in tasks_mod.IN_PROGRESS)
        limit = int(services.settings.factory_max_parallel)
        if busy >= limit:
            raise ValueError(f"the worker pool is full ({busy} in progress)")
    elif task.status != "assigned":
        raise ValueError(f"task {task.id} is {task.status}; it cannot be assigned now")
    if target.id in _busy_builders(board) and task.assignee_id != target.id:
        raise ValueError(f"{target.name} is already working on another task")
    branch = f"task/{task.id}"
    task_workspace(services, run_id, task.id)
    services.store.events.emit(run_id, EventType.TASK_ASSIGNED, by.id if by else SYSTEM,
                               payload={"task_id": task.id, "agent_id": target.id,
                                        "agent_name": target.name, "branch": branch,
                                        "by": by.name if by else "factory"})
    services.store.send_memo(Memo(
        run_id=run_id, kind="task", from_id=by.id if by else SYSTEM, to_id=target.id,
        subject=f"Task {task.id}: {task.title}"[:200],
        body=task_memo_body(task, branch=branch, note=note, by=by.name if by else "")))


def idle_builders(services: Services, run_id: str, board: list[Task]) -> list[AgentSpec]:
    busy = _busy_builders(board)
    return [a for a in services.store.list_agents(run_id)
            if a.status != "retired" and not a.protected and a.role in ("builder", "fixer")
            and "task_done" in a.tools and a.id not in busy]


def auto_assign(services: Services, run_id: str) -> list[str]:
    """Hand ready tasks to free builders while the worker pool has room. Returns the task
    ids assigned, in board order."""
    from aicorp.runtime import tasks as tasks_mod

    out: list[str] = []
    while True:
        board = tasks_mod.board(services, run_id)
        busy = sum(1 for t in board if t.status in tasks_mod.IN_PROGRESS)
        if busy >= int(services.settings.factory_max_parallel):
            return out
        ready = tasks_mod.ready_tasks(board)
        free = idle_builders(services, run_id, board)
        if not ready or not free:
            return out
        assign(services, run_id, ready[0], free[0])
        out.append(ready[0].id)


def handoff(services: Services, run_id: str, model: BaseModel, *, from_id: str,
            to_id: str) -> None:
    """Log a typed hand-over (models/handoffs.py) as a `handoff` event."""
    data = model.model_dump(mode="json")
    services.store.events.emit(run_id, EventType.HANDOFF, from_id, target_id=to_id,
                               payload={"schema": type(model).__name__, "from_id": from_id,
                                        "to_id": to_id, "task_id": data.get("task_id"),
                                        "data": data})


def _role_id(services: Services, run_id: str, role: str) -> str:
    agent = next((a for a in services.store.list_agents(run_id) if a.role == role), None)
    return agent.id if agent else SYSTEM


def task_done_handoff(services: Services, run_id: str, builder: AgentSpec,
                      h: TaskHandoff) -> None:
    """The builder's TaskHandoff to the tester. Low confidence or open questions also
    reach the CEO now, while the test runs (the test is not delayed)."""
    handoff(services, run_id, h, from_id=builder.id, to_id=_role_id(services, run_id, "tester"))
    if h.confidence == "low" or h.questions:
        ceo = _role_id(services, run_id, "ceo")
        if ceo != SYSTEM:
            lines = [f"{builder.name} handed over task {h.task_id} with "
                     f"{h.confidence} confidence."]
            if h.assumptions:
                lines.append("Assumptions:\n" + "\n".join(f"- {a}" for a in h.assumptions))
            if h.questions:
                lines.append("Questions:\n" + "\n".join(f"- {q}" for q in h.questions))
            lines.append("The tester is testing it now. If an assumption is wrong, answer "
                         "with answer_question (update_spec=true changes the task's spec).")
            services.store.send_memo(Memo(
                run_id=run_id, kind="question", from_id=builder.id, to_id=ceo,
                subject=f"Check task {h.task_id}: {h.confidence} confidence"[:200],
                body="\n\n".join(lines)))


def factory_brief(goal: str, board_lines: str) -> str:
    """The CEO's first memo in a factory run. Code assigns tasks; the CEO handles what
    code cannot: questions, escalations, splitting or re-assigning stuck tasks."""
    return (f"Goal: {goal}\n\nThe task board:\n{board_lines}\n\nThe factory hands each "
            "ready task to a free builder on its own branch, tests it, has it reviewed and "
            "merges it; you do not need to assign tasks. You will hear from builders who "
            "have a question about the spec, and about tasks that are stuck. Answer from the "
            "goal and the brief; re-assign a stuck task with assign_task, or split it with "
            "add_tasks. The project is done when every task is merged and the final test "
            "passes.")
