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
    # Software factory: added tasks are tested, reviewed and merged like planned ones.
    factory_run = _factory.is_factory(ctx.services, ctx.run_id)
    known = {t.id for t in tasks_mod.board(ctx.services, ctx.run_id)}
    for plan in args.tasks:
        if not plan.title.strip() or not plan.spec.strip():
            raise ToolDenied("every task needs a title and a spec")
    for plan in args.tasks:  # a dependency must already be on the board (no forever-wait)
        unknown = [d.strip() for d in plan.depends_on if d.strip() and d.strip() not in known]
        if unknown:
            raise ToolDenied(f"{plan.title.strip()[:60]} depends on {', '.join(unknown)}, "
                             f"which is not on the task board (tasks: "
                             f"{', '.join(sorted(known)) or 'none'}); nothing was added")
    for plan in args.tasks:
        try:
            ids.append(tasks_mod.add_task(ctx.services, ctx.run_id, plan,
                                          actor_id=ctx.agent.id, added_by=ctx.agent.name,
                                          factory=factory_run))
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


# -- Software factory (Task 10): builders ask the planner, the CEO answers --

class AskQuestionArgs(BaseModel):
    task_id: str
    question: str = Field(min_length=1, max_length=2000,
                          description="What the spec does not tell you.")
    blocking: bool = Field(default=True,
                           description="True when you cannot go on without the answer.")


class AnswerQuestionArgs(BaseModel):
    task_id: str
    answer: str = Field(min_length=1, max_length=2000)
    update_spec: bool = Field(default=False,
                              description="True adds the answer to the task's spec.")


def _ask_question(ctx: ToolContext, args: AskQuestionArgs) -> str:
    from aicorp.models.handoffs import SpecGap

    task = _task(ctx, args.task_id)
    if task.assignee_id != ctx.agent.id or task.status not in tasks_mod.IN_PROGRESS:
        raise ToolDenied(f"task {task.id} is not a task you are working on")
    ceo = next((a for a in ctx.services.store.list_agents(ctx.run_id)
                if a.role == "ceo" and a.status != "retired"), None)
    if ceo is None:
        raise ToolDenied("there is no CEO to ask")
    question = args.question.strip()
    _factory.handoff(ctx.services, ctx.run_id,
                     SpecGap(task_id=task.id, question=question, blocking=args.blocking),
                     from_id=ctx.agent.id, to_id=ceo.id)
    ctx.services.store.send_memo(Memo(
        run_id=ctx.run_id, kind="question", from_id=ctx.agent.id, to_id=ceo.id,
        subject=f"Question on task {task.id}"[:200],
        body=(f"{ctx.agent.name} asks about task {task.id} ({task.title}):\n\n{question}\n\n"
              f"Answer with answer_question(task_id=\"{task.id}\", answer=..., "
              f"update_spec=true if the answer changes what the task must do). Answer from "
              f"the goal and the brief; if they do not settle it, choose the most reasonable "
              f"option and say so.")[:4000]))
    if args.blocking:
        return "question sent to the CEO; stop here and wait for the answer memo"
    return "question sent to the CEO; carry on with your best assumption meanwhile"


def _answer_question(ctx: ToolContext, args: AnswerQuestionArgs) -> str:
    task = _task(ctx, args.task_id)
    answer = args.answer.strip()
    asked = [e for e in ctx.services.store.events.query(ctx.run_id, types=[EventType.HANDOFF])
             if e.payload.get("schema") == "SpecGap" and e.payload.get("task_id") == task.id]
    to_id = asked[-1].payload.get("from_id") if asked else task.assignee_id
    if args.update_spec:
        ctx.services.store.events.emit(ctx.run_id, EventType.TASK_SPEC_UPDATED, ctx.agent.id,
                                       payload={"task_id": task.id, "text": answer})
    if to_id:
        ctx.services.store.send_memo(Memo(
            run_id=ctx.run_id, kind="answer", from_id=ctx.agent.id, to_id=str(to_id),
            subject=f"Answer on task {task.id}"[:200],
            body=(f"{answer}" + ("\n\n(This is now part of the task's spec.)"
                                 if args.update_spec else ""))[:4000]))
    return f"answered on task {task.id}" + (" and updated its spec" if args.update_spec else "")


ASK_QUESTION = ToolSpec(
    name="ask_question",
    description="Ask the CEO about YOUR task when its spec leaves something open.",
    args_model=AskQuestionArgs, handler=_ask_question)
ANSWER_QUESTION = ToolSpec(
    name="answer_question",
    description="Answer a builder's question on a task (optionally adding it to the spec).",
    args_model=AnswerQuestionArgs, handler=_answer_question)
