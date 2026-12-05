"""Software factory (docs/software-factory.md).

Medium and large coding projects run as a factory: the CEO plans a task graph (with
dependencies and file claims), code hands ready tasks to builders, each task is built on
its own git branch and worktree, tested, reviewed and merged. Small runs keep the
one-builder path. A run is a factory run when its log has a `run.factory` event (written
once by ceo_plan), so every later step asks `is_factory` instead of re-deciding.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM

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
