"""Tasks-mode tools (work modes, 2026-12-04): assign_task and add_tasks for the CEO,
task_done for builders and fixers. Agents only get them in a tasks run
(runtime/modes.tools_for_mode)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from aicorp.errors import ToolDenied
from aicorp.models.events import EventType
from aicorp.models.handoffs import TaskHandoff
from aicorp.models.memos import Memo
from aicorp.models.org import TaskPlan
from aicorp.runtime import factory as _factory
from aicorp.runtime import tasks as tasks_mod
from aicorp.tools.base import ToolContext, ToolSpec

_ASSIGNABLE_ROLES = ("builder", "fixer", "planner")


class AssignTaskArgs(BaseModel):
    task_id: str = Field(description="The task id, e.g. T3.")
    agent: str = Field(description="NAME of the builder who does it.")
    note: str = Field(default="", description="Anything extra the builder should know.")


class AddTasksArgs(BaseModel):
    tasks: list[TaskPlan] = Field(min_length=1, max_length=20)


class TaskDoneArgs(BaseModel):
    """The TaskHandoff fields (models/handoffs.py); only task_id and summary required."""

    task_id: str
    summary: str = Field(description="What you built and where (paths).")
    files_changed: list[str] = Field(default_factory=list)
    tests_run: list[str] = Field(default_factory=list,
                                 description="Every test command you ran and its result.")
    confidence: Literal["low", "medium", "high"] = Field(
        default="medium", description="How sure you are it meets the spec.")
    assumptions: list[str] = Field(default_factory=list,
                                   description="Choices the spec left open that you made.")
    questions: list[str] = Field(default_factory=list,
                                 description="Open questions for the CEO, if any.")


def _task(ctx: ToolContext, task_id: str) -> tasks_mod.Task:
    task = tasks_mod.get_task(ctx.services, ctx.run_id, task_id.strip())
    if task is None:
        raise ToolDenied(f"unknown task {task_id!r}")
    return task


def _assign_task(ctx: ToolContext, args: AssignTaskArgs) -> str:
    store = ctx.services.store
    task = _task(ctx, args.task_id)
    if task.status in ("passed", "failed", "testing"):
        raise ToolDenied(f"task {task.id} is {task.status}; it cannot be assigned now")
    target = store.get_agent_by_name(ctx.run_id, args.agent)
    if (target is None or target.protected or target.status == "retired"
            or target.role not in _ASSIGNABLE_ROLES or "task_done" not in target.tools):
        raise ToolDenied(f"{args.agent!r} is not a builder who can take tasks")
    if _factory.is_factory(ctx.services, ctx.run_id):
        try:
            _factory.assign(ctx.services, ctx.run_id, task, target, by=ctx.agent,
                            note=args.note)
        except ValueError as exc:
            raise ToolDenied(str(exc)) from exc
        return f"assigned {task.id} to {target.name}"
    store.events.emit(ctx.run_id, EventType.TASK_ASSIGNED, ctx.agent.id, payload={
        "task_id": task.id, "agent_id": target.id, "agent_name": target.name})
    criteria = "\n".join(f"- {c}" for c in task.acceptance_criteria) or "- (none given)"
    body = (f"Task {task.id}: {task.title}\n\n{task.spec}\n\nAcceptance criteria:\n{criteria}"
            f"\n\nBuild it with tests, run them, then call task_done(task_id=\"{task.id}\", "
            "summary=...). The independent tester tests it straight away.")
    if args.note.strip():
        body += f"\n\nNote from {ctx.agent.name}: {args.note.strip()}"
    store.send_memo(Memo(run_id=ctx.run_id, kind="task", from_id=ctx.agent.id,
                         to_id=target.id, subject=f"Task {task.id}: {task.title}"[:200],
                         body=body))
    return f"assigned {task.id} to {target.name}"


def _add_tasks(ctx: ToolContext, args: AddTasksArgs) -> str:
    ids = []
    for plan in args.tasks:
        if not plan.title.strip() or not plan.spec.strip():
            raise ToolDenied("every task needs a title and a spec")
        try:
            ids.append(tasks_mod.add_task(ctx.services, ctx.run_id, plan,
                                          actor_id=ctx.agent.id, added_by=ctx.agent.name))
        except ValueError as exc:
            raise ToolDenied(str(exc)) from exc
    return f"added {', '.join(ids)}; assign them with assign_task"


def _task_done(ctx: ToolContext, args: TaskDoneArgs) -> str:
    task = _task(ctx, args.task_id)
    if task.assignee_id != ctx.agent.id:
        who = task.assignee_name or "nobody yet"
        raise ToolDenied(f"task {task.id} is assigned to {who}, not to you")
    if task.status != "assigned":
        raise ToolDenied(f"task {task.id} is {task.status}; only a task you are building "
                         "can be marked done")
    ws = _factory.workspace_for(ctx.services, ctx.run_id, ctx.agent.id)
    commit = ws.commit(f"{ctx.agent.name}: task {task.id} done", author=ctx.agent.name) \
        or ws.head_sha()
    ctx.services.store.events.emit(ctx.run_id, EventType.TASK_DONE, ctx.agent.id, payload={
        "task_id": task.id, "agent_id": ctx.agent.id, "summary": args.summary.strip()[:1000],
        "commit": commit})
    if _factory.is_factory(ctx.services, ctx.run_id):
        _factory.task_done_handoff(ctx.services, ctx.run_id, ctx.agent,
                                   TaskHandoff(**args.model_dump()))
    return f"task {task.id} handed to the tester (commit {str(commit)[:8]})"


ASSIGN_TASK = ToolSpec(
    name="assign_task",
    description="Hand a task from the task board to one builder (sends them a task memo).",
    args_model=AssignTaskArgs, handler=_assign_task)
ADD_TASKS = ToolSpec(
    name="add_tasks",
    description="Put new tasks on the task board (e.g. tasks the owner sent you).",
    args_model=AddTasksArgs, handler=_add_tasks)
TASK_DONE = ToolSpec(
    name="task_done",
    description="Mark YOUR task finished; the independent tester then tests it.",
    args_model=TaskDoneArgs, handler=_task_done)
