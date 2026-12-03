"""The shared task board (2026-12-03): who owns which task, and its status.

The event log is the truth, so the board has no table of its own. It is folded from
events by the same rules as the UI and `aicorp replay` (bus/replay.py, ui/state.js):

- a memo of kind "task" to a non-protected agent IS a new task (id = memo id, title =
  subject, owner = recipient, created_by = sender, status "todo");
- the owner reading that memo moves it to "in_progress";
- task.updated (payload task_id, status?, owner_id?, note) records every later change:
  the update_task tool, and HR moving a retired agent's open tasks to its manager.

The spec lives next to it in the approved proposal (Run.approved_proposal), and the org
chart and token counters in the agent rows and the ledger.
"""

from __future__ import annotations

from aicorp.bus import replay
from aicorp.bus.contracts import Store
from aicorp.bus.replay import TASK_STATUSES, CompanySnapshot, TaskView
from aicorp.models.events import EventType
from aicorp.models.org import AgentSpec

OPEN_STATUSES: frozenset[str] = frozenset({"todo", "in_progress", "blocked"})
_BOARD_EVENTS = [EventType.AGENT_HIRED, EventType.MEMO_SENT, EventType.MEMO_READ,
                 EventType.TASK_UPDATED]
MAX_NOTE_CHARS = 300
_PROMPT_TASKS = 12  # open team tasks shown in a turn prompt (the agent's own are all shown)


def tasks(store: Store, run_id: str) -> list[TaskView]:
    """The run's tasks in creation order (only the events the board needs are read)."""
    snap = CompanySnapshot()
    for event in store.events.query(run_id, types=_BOARD_EVENTS):
        replay.apply(snap, event)
    return snap.tasks


def get_task(store: Store, run_id: str, task_id: str) -> TaskView | None:
    return next((t for t in tasks(store, run_id) if t.id == task_id), None)


def update(store: Store, run_id: str, task_id: str, *, actor_id: str,
           status: str | None = None, owner_id: str | None = None, note: str = "") -> None:
    """Emit task.updated. The caller has checked the task exists and who may change it."""
    if status is not None and status not in TASK_STATUSES:
        raise ValueError(f"unknown task status {status!r}")
    payload: dict[str, object] = {"task_id": task_id, "note": note[:MAX_NOTE_CHARS]}
    if status is not None:
        payload["status"] = status
    if owner_id is not None:
        payload["owner_id"] = owner_id
    task = get_task(store, run_id, task_id)
    target = owner_id or (task.owner_id if task is not None else None)
    store.events.emit(run_id, EventType.TASK_UPDATED, actor_id, target_id=target,
                      payload=payload)


def reassign_open(store: Store, agent: AgentSpec, *, actor_id: str, reason: str) -> int:
    """Move every open task of `agent` to its manager (when the manager is an agent), so the
    board never shows work owned by someone who left. Returns how many moved."""
    try:
        manager = store.get_agent(agent.reports_to)
    except Exception:  # noqa: BLE001 - reports to the owner: nothing to move to
        return 0
    moved = 0
    for task in tasks(store, agent.run_id):
        if task.owner_id == agent.id and task.status in OPEN_STATUSES:
            update(store, agent.run_id, task.id, actor_id=actor_id, owner_id=manager.id,
                   status="todo", note=f"moved from {agent.name}: {reason}")
            moved += 1
    return moved


def prompt_lines(board: list[TaskView], me: AgentSpec, roster: list[AgentSpec]) -> list[str]:
    """The task board as a turn prompt shows it: the agent's own open tasks (with ids, for
    update_task), then a short view of the team's other open tasks."""
    names = {a.id: a.name for a in roster}

    def line(t: TaskView) -> str:
        note = f" — {t.note}" if t.note else ""
        return (f"- [{t.status}] {t.title} (task_id {t.id}, owner {names.get(t.owner_id, t.owner_id)}, "
                f"from {names.get(t.created_by, t.created_by)}){note}")

    mine = [t for t in board if t.owner_id == me.id and t.status in OPEN_STATUSES]
    others = [t for t in board if t.owner_id != me.id and t.status in OPEN_STATUSES]
    done = sum(1 for t in board if t.status == "done")
    out = ["", f"Task board ({len(board)} tasks, {done} done; every task memo is a task):"]
    out.append("Your open tasks:" if mine else "Your open tasks: none")
    out += [line(t) for t in mine]
    if others:
        out.append("Team's other open tasks:")
        out += [line(t) for t in others[:_PROMPT_TASKS]]
        if len(others) > _PROMPT_TASKS:
            out.append(f"- ... and {len(others) - _PROMPT_TASKS} more")
    return out
