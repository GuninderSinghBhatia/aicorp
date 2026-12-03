"""Task board tool: update_task (2026-12-03). See bus/board.py.

Tasks are created by sending a memo of kind "task" (send_memo); this tool changes one.
Who may change a task: its owner (status and note) and whoever assigned it (status, note,
and handing it to another agent). Everyone reads the whole board in their turn prompt.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from aicorp.bus import board
from aicorp.errors import ToolDenied
from aicorp.tools.base import ToolContext, ToolSpec


class UpdateTaskArgs(BaseModel):
    task_id: str = Field(description="The task id shown on the task board (a task memo's id).")
    status: Literal["todo", "in_progress", "blocked", "done"] | None = Field(
        default=None, description="New status; leave empty to keep it.")
    note: str = Field(default="", description="One line: what changed, or what blocks it.")
    owner: str = Field(
        default="",
        description="Hand the task to this colleague (NAME). Only whoever assigned the task "
        "may do this.")


def _update_task(ctx: ToolContext, args: UpdateTaskArgs) -> str:
    store = ctx.services.store
    task = board.get_task(store, ctx.run_id, args.task_id.strip())
    if task is None:
        raise ToolDenied(f"unknown task {args.task_id!r}; use a task_id from the task board")
    me = ctx.agent
    if me.id not in (task.owner_id, task.created_by):
        raise ToolDenied("only the task's owner or whoever assigned it may change it")
    new_owner = None
    if args.owner.strip():
        if me.id != task.created_by:
            raise ToolDenied("only whoever assigned the task may hand it to someone else")
        target = store.get_agent_by_name(ctx.run_id, args.owner.strip())
        if target is None or target.status == "retired" or target.protected:
            raise ToolDenied(f"{args.owner!r} is not an active colleague")
        if target.id != task.owner_id:
            new_owner = target.id
    if args.status is None and new_owner is None and not args.note.strip():
        raise ToolDenied("nothing to change: give a status, a note or a new owner")
    board.update(store, ctx.run_id, task.id, actor_id=me.id, status=args.status,
                 owner_id=new_owner, note=args.note.strip())
    status = args.status or task.status
    handed = f", now owned by {args.owner.strip()}" if new_owner else ""
    return (f"task {task.id} ({task.title}) is {status}{handed}. Tell whoever needs to know "
            "with send_memo; the board does not send memos.")


UPDATE_TASK = ToolSpec(
    name="update_task",
    description=(
        "Change a task on the shared task board: its status (todo, in_progress, blocked, "
        "done), a one-line note, or (if you assigned it) its owner. New tasks are created "
        "by sending a memo of kind 'task'."
    ),
    args_model=UpdateTaskArgs,
    handler=_update_task,
)
