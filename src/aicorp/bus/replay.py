"""Replay a run from its event log, with no LLM call. Part D V4 item 5. FROZEN (Phase 0):
the models and function signatures below; stream S4 implements the bodies.

The folding rules live in docs/event-stream.md and are shared with the UI's JavaScript
reducer (src/aicorp/ui/state.js): both must produce the same CompanySnapshot for the same
events (an integration test compares them on tests/fixtures/v4_*.events.json).
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import sys
from collections.abc import Callable, Iterable, Iterator
from typing import Any, Literal

from pydantic import BaseModel, Field

from aicorp.config import Settings
from aicorp.errors import NotFound
from aicorp.models.events import Event, EventType
from aicorp.models.run import RunStatus

ACTIVITY_WINDOW = 20  # seqs: an agent whose last llm/tool call is this recent is "working"

Activity = Literal["working", "idle", "blocked", "retired"]


class AgentView(BaseModel):
    id: str
    name: str
    role: str
    team: str
    parent_id: str | None = None
    reports_to: str
    protected: bool = False
    budget_usd: float = 0.0
    spent_usd: float = 0.0
    status: Literal["active", "idle", "retired"] = "active"
    unread: int = 0
    last_active_seq: int = 0
    blocked_seq: int = 0
    activity: Activity = "idle"  # derived when the snapshot is read (docs/event-stream.md 3)


class MemoView(BaseModel):
    id: str
    seq: int
    kind: str
    from_id: str
    to_id: str
    subject: str
    body: str = ""
    artifact_refs: list[str] = Field(default_factory=list)
    thread_id: str | None = None
    read: bool = False


class TranscriptLine(BaseModel):
    seq: int
    round: int
    speaker: str
    text: str


class MeetingView(BaseModel):
    id: str
    seq: int
    trigger: str
    agenda: str
    participant_names: list[str] = Field(default_factory=list)
    max_rounds: int = 0
    transcript: list[TranscriptLine] = Field(default_factory=list)
    decision: str | None = None
    owner_input: Any = None
    open: bool = True


TaskStatus = Literal["todo", "in_progress", "blocked", "done"]
TASK_STATUSES: tuple[str, ...] = ("todo", "in_progress", "blocked", "done")


class TaskView(BaseModel):
    """One task on the shared board. A memo of kind "task" to a (non-protected) agent is a
    new task: id = memo id, title = subject, owner = recipient, created_by = sender. Reading
    that memo moves a "todo" task to "in_progress"; task.updated records every later change
    (status, owner, note)."""

    id: str
    seq: int
    title: str
    owner_id: str
    created_by: str
    status: TaskStatus = "todo"
    note: str = ""
    updated_seq: int = 0


class PendingView(BaseModel):
    kind: str  # "org_approval" | "meeting"
    seq: int
    payload: dict[str, Any] = Field(default_factory=dict)


class CompanySnapshot(BaseModel):
    run_id: str = ""
    goal: str = ""
    template: str = ""
    status: RunStatus = "planning"
    failure_reason: str | None = None
    cap_usd: float = 0.0
    spent_usd: float = 0.0
    killed: bool = False
    hiring_frozen: bool = False
    proposal: dict[str, Any] | None = None
    pending: PendingView | None = None
    agents: dict[str, AgentView] = Field(default_factory=dict)  # hire order
    memos: list[MemoView] = Field(default_factory=list)  # send order
    meetings: list[MeetingView] = Field(default_factory=list)  # start order
    artifacts: dict[str, str] = Field(default_factory=dict)  # path -> artifact id
    verdict: dict[str, Any] | None = None
    # GitHub backup: {ok, repo, url, error} of the latest upload, or None
    backup: dict[str, Any] | None = None
    tasks: list[TaskView] = Field(default_factory=list)  # shared task board, creation order
    last_seq: int = 0
    event_count: int = 0


# ---- folding (docs/event-stream.md section 3, implemented literally) -------------------

_TERMINAL = ("finished", "failed", "halted")

_Handler = Callable[[CompanySnapshot, Event, int, dict[str, Any]], None]


def _text(payload: dict[str, Any], key: str) -> str:
    """A string field: the value if it is a JSON string, else "" (wrong type = missing)."""
    value = payload.get(key)
    return value if isinstance(value, str) else ""


def _opt_text(value: Any) -> str | None:
    """A nullable string field: the value if it is a JSON string, else None."""
    return value if isinstance(value, str) else None


def _num(value: Any) -> float:
    """A finite JSON number (never a boolean), else 0."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value) if math.isfinite(value) else 0.0


def _int(value: Any) -> int:
    """A whole JSON number (never a boolean), else 0."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return 0


def _texts(value: Any) -> list[str]:
    """A list field: its string items (anything else is dropped)."""
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _run_started(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    snap.run_id = event.run_id
    snap.goal = _text(p, "goal")
    snap.template = _text(p, "template")
    snap.cap_usd = _num(p.get("budget_usd"))
    snap.status = "planning"


def _template_selected(snap: CompanySnapshot, event: Event, seq: int,
                       p: dict[str, Any]) -> None:
    snap.template = _text(p, "template")


def _org_proposed(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    snap.proposal = copy.deepcopy(p)


def _human_interrupt(snap: CompanySnapshot, event: Event, seq: int,
                     p: dict[str, Any]) -> None:
    kind = _text(p, "kind")
    snap.pending = PendingView(kind=kind, seq=seq, payload=copy.deepcopy(p))
    if kind == "org_approval":
        snap.status = "awaiting_approval"


def _human_reply(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    snap.pending = None


def _org_approved(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    snap.status = "running"
    snap.proposal = copy.deepcopy(p)


def _killswitch(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    snap.killed = True


def _freeze_on(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    snap.hiring_frozen = True


def _freeze_off(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    snap.hiring_frozen = False


def _run_finished(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    snap.status = "finished"
    snap.failure_reason = None
    snap.pending = None


def _run_failed(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    snap.status = "halted" if p.get("status") == "halted" else "failed"
    snap.failure_reason = _opt_text(p.get("reason"))
    snap.pending = None


def _test_verdict(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    snap.verdict = copy.deepcopy(p)


def _backup_pushed(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    snap.backup = {"ok": True, "repo": _text(p, "repo"), "url": _text(p, "url"), "error": ""}


def _backup_failed(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    prev = snap.backup or {}
    snap.backup = {"ok": False, "repo": _text(p, "repo") or prev.get("repo", ""),
                   "url": prev.get("url", ""), "error": _text(p, "error")}


def _agent_hired(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    agent_id = event.target_id
    if not agent_id:  # missing or empty target: ignored
        return
    parent = _opt_text(p.get("parent_id"))
    snap.agents[agent_id] = AgentView(
        id=agent_id, name=_text(p, "name"), role=_text(p, "role"), team=_text(p, "team"),
        parent_id=None if parent is None else str(parent),
        reports_to=_text(p, "reports_to"), protected=p.get("protected") is True,
        budget_usd=_num(p.get("budget_usd")), spent_usd=0.0, status="active", unread=0,
        last_active_seq=0, blocked_seq=0,
    )


def _agent_status(status: Literal["active", "idle", "retired"]) -> _Handler:
    def handler(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
        agent = snap.agents.get(event.target_id or "")
        if agent is not None:
            agent.status = status
    return handler


def _budget_allocated(snap: CompanySnapshot, event: Event, seq: int,
                      p: dict[str, Any]) -> None:
    agent = snap.agents.get(event.target_id or "")
    if agent is not None:
        agent.budget_usd = _num(p.get("new"))


def _agent_reparented(snap: CompanySnapshot, event: Event, seq: int,
                      p: dict[str, Any]) -> None:
    agent = snap.agents.get(event.target_id or "")
    if agent is not None:
        agent.parent_id = _opt_text(p.get("new_parent_id"))
        agent.reports_to = _text(p, "reports_to")


def _budget_charged(snap: CompanySnapshot, event: Event, seq: int,
                    p: dict[str, Any]) -> None:
    usd = _num(p.get("usd"))
    snap.spent_usd += usd
    agent = snap.agents.get(event.actor_id)
    if agent is not None:
        agent.spent_usd += usd


def _active(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    agent = snap.agents.get(event.actor_id)
    if agent is not None:
        agent.last_active_seq = seq


def _tool_denied(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    agent = snap.agents.get(event.actor_id)
    if agent is not None:
        agent.blocked_seq = seq


def _budget_exceeded(snap: CompanySnapshot, event: Event, seq: int,
                     p: dict[str, Any]) -> None:
    if p.get("scope") != "agent":
        return
    agent = snap.agents.get(_text(p, "agent_id"))
    if agent is not None:
        agent.blocked_seq = seq


def _memo_sent(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    to_id = event.target_id or ""
    thread = _opt_text(p.get("thread_id"))
    snap.memos.append(MemoView(
        id=_text(p, "memo_id"), seq=seq, kind=_text(p, "kind"), from_id=event.actor_id,
        to_id=to_id, subject=_text(p, "subject"), body=_text(p, "body"),
        artifact_refs=_texts(p.get("artifact_refs")),
        thread_id=thread, read=False,
    ))
    agent = snap.agents.get(to_id)
    if agent is not None:
        agent.unread += 1
        if _text(p, "kind") == "task" and not agent.protected:
            snap.tasks.append(TaskView(
                id=_text(p, "memo_id"), seq=seq, title=_text(p, "subject"), owner_id=to_id,
                created_by=event.actor_id, status="todo", note="", updated_seq=seq))


def _memo_read(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    memo = next((m for m in snap.memos if m.id == event.target_id), None)
    if memo is None or memo.read:
        return
    memo.read = True
    agent = snap.agents.get(memo.to_id)
    if agent is not None:
        agent.unread = max(0, agent.unread - 1)
    task = _find_task(snap, memo.id)
    if task is not None and task.status == "todo":
        task.status = "in_progress"
        task.updated_seq = seq


def _find_task(snap: CompanySnapshot, task_id: Any) -> TaskView | None:
    return next((t for t in snap.tasks if t.id == task_id), None)


def _task_updated(snap: CompanySnapshot, event: Event, seq: int, p: dict[str, Any]) -> None:
    task = _find_task(snap, p.get("task_id"))
    if task is None:
        return
    status = p.get("status")
    if isinstance(status, str) and status in TASK_STATUSES:
        task.status = status  # type: ignore[assignment]
    owner = p.get("owner_id")
    if isinstance(owner, str) and owner in snap.agents:
        task.owner_id = owner
    task.note = _text(p, "note")
    task.updated_seq = seq


def _budget_topped_up(snap: CompanySnapshot, event: Event, seq: int,
                      p: dict[str, Any]) -> None:
    snap.cap_usd = _num(p.get("new_cap"))


def _meeting_started(snap: CompanySnapshot, event: Event, seq: int,
                     p: dict[str, Any]) -> None:
    snap.meetings.append(MeetingView(
        id=event.id, seq=seq, trigger=_text(p, "trigger"), agenda=_text(p, "agenda"),
        participant_names=_texts(p.get("participant_names")),
        max_rounds=_int(p.get("max_rounds")), transcript=[], decision=None,
        owner_input=None, open=True,
    ))


def _find_meeting(snap: CompanySnapshot, meeting_id: Any) -> MeetingView | None:
    return next((m for m in snap.meetings if m.id == meeting_id), None)


def _meeting_message(snap: CompanySnapshot, event: Event, seq: int,
                     p: dict[str, Any]) -> None:
    meeting = _find_meeting(snap, p.get("meeting_id"))
    if meeting is not None:
        meeting.transcript.append(TranscriptLine(
            seq=seq, round=_int(p.get("round")), speaker=_text(p, "speaker"),
            text=_text(p, "text")))


def _meeting_decision(snap: CompanySnapshot, event: Event, seq: int,
                      p: dict[str, Any]) -> None:
    meeting = _find_meeting(snap, p.get("meeting_id"))
    if meeting is not None:
        meeting.decision = _opt_text(p.get("decision"))
        meeting.owner_input = copy.deepcopy(p.get("owner_input"))
        meeting.open = False


def _artifact_written(snap: CompanySnapshot, event: Event, seq: int,
                      p: dict[str, Any]) -> None:
    snap.artifacts[_text(p, "path")] = _text(p, "artifact_id")


_HANDLERS: dict[EventType, _Handler] = {
    EventType.RUN_STARTED: _run_started,
    EventType.ORG_TEMPLATE_SELECTED: _template_selected,
    EventType.ORG_PROPOSED: _org_proposed,
    EventType.HUMAN_INTERRUPT: _human_interrupt,
    EventType.HUMAN_REPLY: _human_reply,
    EventType.ORG_APPROVED: _org_approved,
    EventType.KILLSWITCH_ENGAGED: _killswitch,
    EventType.FREEZE_ON: _freeze_on,
    EventType.FREEZE_OFF: _freeze_off,
    EventType.RUN_FINISHED: _run_finished,
    EventType.RUN_FAILED: _run_failed,
    EventType.TEST_VERDICT: _test_verdict,
    EventType.BACKUP_PUSHED: _backup_pushed,
    EventType.BACKUP_FAILED: _backup_failed,
    EventType.AGENT_HIRED: _agent_hired,
    EventType.AGENT_IDLE: _agent_status("idle"),
    EventType.AGENT_REACTIVATED: _agent_status("active"),
    EventType.AGENT_RETIRED: _agent_status("retired"),
    EventType.BUDGET_CHARGED: _budget_charged,
    EventType.BUDGET_ALLOCATED: _budget_allocated,
    EventType.AGENT_REPARENTED: _agent_reparented,
    EventType.LLM_CALL: _active,
    EventType.TOOL_CALL: _active,
    EventType.TOOL_DENIED: _tool_denied,
    EventType.BUDGET_EXCEEDED: _budget_exceeded,
    EventType.MEMO_SENT: _memo_sent,
    EventType.MEMO_READ: _memo_read,
    EventType.MEETING_STARTED: _meeting_started,
    EventType.MEETING_MESSAGE: _meeting_message,
    EventType.MEETING_DECISION: _meeting_decision,
    EventType.ARTIFACT_WRITTEN: _artifact_written,
    EventType.TASK_UPDATED: _task_updated,
    EventType.BUDGET_TOPPED_UP: _budget_topped_up,
}


def apply(snap: CompanySnapshot, event: Event) -> CompanySnapshot:
    """Fold one event into the snapshot (in place) and return it. Pure: no I/O, no LLM.
    `activity` is NOT updated here (see with_activity)."""
    seq = event.seq or 0
    snap.last_seq = seq
    snap.event_count += 1
    handler = _HANDLERS.get(event.type)
    if handler is not None:
        handler(snap, event, seq, event.payload or {})
    return snap


def _activity(agent: AgentView, snap: CompanySnapshot) -> Activity:
    if agent.status == "retired":
        return "retired"
    if snap.status in _TERMINAL:
        return "idle"
    if snap.pending is not None or snap.killed:  # waiting on the owner, or stopping
        return "idle"
    if agent.status == "idle":
        return "idle"
    if agent.blocked_seq > agent.last_active_seq:
        return "blocked"
    if agent.last_active_seq > 0 and snap.last_seq - agent.last_active_seq <= ACTIVITY_WINDOW:
        return "working"
    return "idle"


def with_activity(snap: CompanySnapshot) -> CompanySnapshot:
    """A copy with every agent's derived `activity` filled in (docs/event-stream.md 3)."""
    out = snap.model_copy(deep=True)
    for agent in out.agents.values():
        agent.activity = _activity(agent, out)
    return out


def snapshot(events: Iterable[Event], *, at_seq: int | None = None) -> CompanySnapshot:
    """Fold events (seq order) up to and including at_seq (None = all) and return the
    snapshot with activity filled in."""
    snap = CompanySnapshot()
    for event in events:
        if at_seq is not None and (event.seq or 0) > at_seq:
            continue
        apply(snap, event)
    return with_activity(snap)


def frames(events: Iterable[Event]) -> Iterator[tuple[Event, CompanySnapshot]]:
    """(event, snapshot after it, with activity) for each event, for step-by-step replay."""
    snap = CompanySnapshot()
    for event in events:
        apply(snap, event)
        yield event, with_activity(snap)


# ---- reading the log (the store only: no services, no LLM client) ---------------------


def load_events(settings: Settings, run_id: str) -> list[Event]:
    """Every event of a run from the store, seq order. Opens no LLM client.
    Raises aicorp.errors.NotFound for an unknown run."""
    from aicorp.bus.factory import is_postgres, open_store

    # no SQLite DB yet: do not create one just to say "unknown"
    if not is_postgres(settings) and not settings.db_path.is_file():
        raise NotFound(f"run {run_id}")
    store = open_store(settings)
    try:
        store.get_run(run_id)  # NotFound for an unknown run
        return store.events.query(run_id)
    finally:
        store.close()


# ---- CLI ----------------------------------------------------------------------------

_EXIT_OK = 0
_EXIT_USAGE = 2
_LAST_MEMOS = 5


def _out(line: str = "") -> None:
    print(line)


def _err(line: str) -> None:
    print(line, file=sys.stderr)


def _usd(value: float) -> str:
    return f"${value:.4f}"


def _clip(text: Any, limit: int) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def _namer(snap: CompanySnapshot) -> Callable[[str | None], str]:
    def name(ident: str | None) -> str:
        if ident is None:
            return "-"
        agent = snap.agents.get(ident)
        return agent.name if agent is not None else ident
    return name


def _event_summary(event: Event, name: Callable[[str | None], str]) -> str:
    p = event.payload or {}
    t = event.type
    if t == EventType.MEMO_SENT:
        return f"-> {name(event.target_id)} [{p.get('kind', '')}] {p.get('subject', '')}"
    if t == EventType.MEMO_READ:
        return f"memo {event.target_id}"
    if t == EventType.BUDGET_CHARGED:
        return f"{_usd(_num(p.get('usd')))} ({p.get('model', '')})"
    if t == EventType.AGENT_HIRED:
        return (f"{p.get('name', '')} ({p.get('role', '')}), "
                f"budget {_usd(_num(p.get('budget_usd')))}")
    if t in (EventType.AGENT_IDLE, EventType.AGENT_REACTIVATED, EventType.AGENT_RETIRED):
        return f"{name(event.target_id)}: {p.get('reason', '')}"
    if t == EventType.MEETING_MESSAGE:
        return f"[{p.get('round', '?')}] {p.get('speaker', '')}: {p.get('text', '')}"
    if t == EventType.MEETING_STARTED:
        return f"{p.get('trigger', '')}: {p.get('agenda', '')}"
    if t == EventType.MEETING_DECISION:
        return str(p.get("decision", ""))
    if t == EventType.TEST_VERDICT:
        return f"{'PASSED' if p.get('passed') else 'FAILED'} (exit code {p.get('exit_code')})"
    if t == EventType.ARTIFACT_WRITTEN:
        return str(p.get("path", ""))
    from aicorp.cli import summarize_payload  # lazy: cli imports this module lazily too

    return summarize_payload(p, 80)


def _status_line(snap: CompanySnapshot) -> str:
    status: str = snap.status
    if snap.failure_reason:
        status += f" ({snap.failure_reason})"
    return status


def _print_step(events: list[Event], as_json: bool) -> None:
    name = _namer(snapshot(events))
    last: CompanySnapshot | None = None
    for event, snap in frames(events):
        last = snap
        summary = _clip(_event_summary(event, name), 70)
        if as_json:
            _out(json.dumps({
                "seq": event.seq, "type": event.type.value, "actor_id": event.actor_id,
                "actor": name(event.actor_id), "summary": summary, "status": snap.status,
                "spent_usd": snap.spent_usd,
            }))
            continue
        _out(f"{event.seq or 0:>5}  {event.type.value:<20}  "
             f"{_clip(name(event.actor_id), 10):<10}  {summary:<70}  | "
             f"{_status_line(snap)} {_usd(snap.spent_usd)}")
    if last is not None and not as_json:
        _out()
        _out(f"Status at seq {last.last_seq}: {_status_line(last)}, spent "
             f"{_usd(last.spent_usd)} of {_usd(last.cap_usd)} cap")


def _print_org(snap: CompanySnapshot) -> None:
    children: dict[str | None, list[AgentView]] = {}
    for agent in snap.agents.values():
        parent = agent.parent_id if agent.parent_id in snap.agents else None
        children.setdefault(parent, []).append(agent)
    _out(f"Org ({len(snap.agents)} agents)")
    if not snap.agents:
        _out("  (nobody hired yet)")
    seen: set[str] = set()

    def walk(parent: str | None, depth: int) -> None:
        for agent in children.get(parent, []):
            if agent.id in seen:
                continue
            seen.add(agent.id)
            tag = ", protected" if agent.protected else ""
            _out(f"  {'  ' * depth}{agent.name} [{agent.role}{tag}]  {agent.status}, "
                 f"{agent.activity}  {_usd(agent.spent_usd)} / {_usd(agent.budget_usd)}"
                 f"  unread {agent.unread}")
            walk(agent.id, depth + 1)

    walk(None, 0)


def _print_view(snap: CompanySnapshot, total: int, at: int | None) -> None:
    name = _namer(snap)
    where = "end" if at is None else f"seq {at}"
    _out(f"Replay of run {snap.run_id} at {where} ({snap.event_count} of {total} events, "
         f"last seq {snap.last_seq})")
    _out(f"Goal:      {snap.goal}")
    _out(f"Template:  {snap.template}")
    _out(f"Status:    {_status_line(snap)}")
    pct = (snap.spent_usd / snap.cap_usd * 100) if snap.cap_usd else 0.0
    _out(f"Spend:     {_usd(snap.spent_usd)} of {_usd(snap.cap_usd)} cap ({pct:.1f}%)")
    _out(f"Killed:    {'yes (kill switch engaged)' if snap.killed else 'no'}")
    _out(f"Hiring:    {'frozen' if snap.hiring_frozen else 'open'}")
    if snap.pending is None:
        _out("Pending:   none")
    else:
        extra = ""
        if snap.pending.kind == "meeting":
            extra = (f" ({snap.pending.payload.get('trigger', '?')}, round "
                     f"{snap.pending.payload.get('round', '?')})")
        elif snap.pending.kind == "budget_topup":
            extra = f" ({snap.pending.payload.get('reason', '?')}: add money or stop)"
        _out(f"Pending:   {snap.pending.kind}{extra}, since seq {snap.pending.seq}")
    _out()
    _print_org(snap)
    _out()
    memos = snap.memos[-_LAST_MEMOS:]
    _out(f"Memos (last {len(memos)} of {len(snap.memos)})")
    if not memos:
        _out("  (none)")
    for m in memos:
        _out(f"  {m.seq:>5}  {name(m.from_id)} -> {name(m.to_id)}  [{m.kind}] "
             f"{_clip(m.subject, 70)}  ({'read' if m.read else 'unread'})")
    _out()
    done = sum(1 for t in snap.tasks if t.status == "done")
    _out(f"Tasks ({len(snap.tasks)}, {done} done)")
    if not snap.tasks:
        _out("  (none)")
    for t in snap.tasks:
        note = f"  ({_clip(t.note, 60)})" if t.note else ""
        _out(f"  [{t.status:<11}] {_clip(t.title, 60)}  owner {name(t.owner_id)}, "
             f"from {name(t.created_by)}{note}")
    _out()
    _out(f"Meetings ({len(snap.meetings)})")
    if not snap.meetings:
        _out("  (none)")
    for mt in snap.meetings:
        state = "open" if mt.open else "closed"
        _out(f"  {mt.trigger or 'meeting'} (seq {mt.seq}, {state}): {_clip(mt.agenda, 80)}")
        _out(f"    participants: {', '.join(mt.participant_names) or '-'}")
        for line in mt.transcript:
            _out(f"    [{line.round}] {line.speaker}: {_clip(line.text, 120)}")
        if mt.decision is not None:
            _out(f"    Decision: {_clip(mt.decision, 200)}")
    _out()
    verdict = snap.verdict
    if verdict is None:
        _out("Verdict:   none (the tester has not ruled)")
    else:
        word = "PASSED" if verdict.get("passed") else "FAILED"
        _out(f"Verdict:   {word} (exit code {verdict.get('exit_code')}, kind "
             f"{verdict.get('kind', 'code')}, attempt {verdict.get('attempt')})")
        for failure in verdict.get("failures") or []:
            _out(f"    - {_clip(failure, 120)}")
    paths = list(snap.artifacts)
    listed = ", ".join(paths[:8]) + (", ..." if len(paths) > 8 else "")
    _out(f"Artifacts: {len(paths)}" + (f" ({listed})" if paths else ""))


def cli_replay(args: argparse.Namespace, settings: Settings) -> int:
    """`aicorp replay <run_id> [--at SEQ] [--json] [--step]`: print the company as it was at
    SEQ (default: the end) — status, org with spend and activity, last memos, meetings,
    verdict — or the snapshot JSON; --step prints one line per event with the running
    status. No LLM call, no graph. Returns the process exit code."""
    try:
        events = load_events(settings, args.run_id)
    except NotFound as exc:
        _err(f"unknown run: {exc}")
        return _EXIT_USAGE
    total = len(events)
    at: int | None = getattr(args, "at", None)
    if at is not None:
        first = events[0].seq or 0 if events else None
        last = events[-1].seq or 0 if events else None
        if first is None or last is None or not first <= at <= last:
            _err(f"--at {at} is outside run {args.run_id}'s events "
                 f"(seq {first if first is not None else '-'} to "
                 f"{last if last is not None else '-'})")
            return _EXIT_USAGE
        events = [e for e in events if (e.seq or 0) <= at]
    if getattr(args, "step", False):
        _print_step(events, bool(getattr(args, "json", False)))
        return _EXIT_OK
    snap = snapshot(events)
    if getattr(args, "json", False):
        _out(json.dumps(snap.model_dump(mode="json"), indent=2))
        return _EXIT_OK
    _print_view(snap, total, at)
    return _EXIT_OK
