"""Work spans in the event log (docs/observability.md).

A span is one unit of work by one agent (an agent turn, the CEO planning, the tester).
It lives in the run's event log, the one source of truth, as two events:

- span.started: its `id` IS the span id. `parent_event_id` = the enclosing span's id (or
  None for a top-level span). payload: name, agent_name, role, team, manager_id, plus
  whatever the caller adds (superstep, model, ...).
- span.ended: `parent_event_id` = the span id. payload: name, status (ok, error,
  aborted, halted, interrupted), duration_ms, outcome, and error_type / error on failure.

While a span is open, every event written to the SAME run by the same thread (or a copy of
its context) gets `parent_event_id` = the span id, unless the writer set one already:
stamp_span() runs inside every EventLog.append. So "which span caused this llm.call /
tool.call / memo.sent" is one column, and the span tree is parent_event_id on span.started.

Spans never raise into callers: if the start event cannot be written the work still runs,
untraced.
"""

from __future__ import annotations

import contextvars
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from aicorp.models.events import Event, EventType

if TYPE_CHECKING:
    from aicorp.bus.contracts import EventLog
    from aicorp.models.org import AgentSpec

_log = logging.getLogger(__name__)

SPAN_STATUSES = ("ok", "error", "aborted", "halted", "interrupted")
_ERROR_PREVIEW = 300


@dataclass
class SpanHandle:
    """The open span. Callers may set status / outcome / error before the block ends."""

    id: str
    run_id: str
    name: str
    actor_id: str
    agent_id: str | None = None
    started: float = field(default_factory=time.monotonic)
    status: str = "ok"
    outcome: str = ""
    error_type: str | None = None
    error: str | None = None

    def fail(self, status: str, *, outcome: str = "", exc: BaseException | None = None) -> None:
        self.status = status if status in SPAN_STATUSES else "error"
        if outcome:
            self.outcome = outcome
        if exc is not None:
            from aicorp.redact import redact

            self.error_type = type(exc).__name__
            self.error = redact(str(exc))[:_ERROR_PREVIEW]


_current: contextvars.ContextVar[SpanHandle | None] = contextvars.ContextVar(
    "aicorp_span", default=None)


def current() -> SpanHandle | None:
    """The innermost open span of this thread / context, or None."""
    return _current.get()


def stamp_span(event: Event) -> Event:
    """Give an event written inside an open span of the same run that span's id as its
    parent_event_id. Called by every EventLog.append; cheap, never raises."""
    try:
        span = _current.get()
        if (span is None or event.parent_event_id is not None or span.run_id != event.run_id
                or event.type == EventType.SPAN_STARTED or event.id == span.id):
            return event
        return event.model_copy(update={"parent_event_id": span.id})
    except Exception:  # noqa: BLE001 - observability must never break a write
        return event


def _agent_fields(agent: AgentSpec | None) -> dict[str, Any]:
    if agent is None:
        return {}
    return {"agent_name": agent.name, "role": agent.role, "team": agent.team,
            "manager_id": agent.parent_id, "model": agent.model}


def _interrupt_like(exc: BaseException) -> bool:
    # LangGraph's interrupt() / Command bubbling: the node pauses, it did not fail.
    return type(exc).__name__ in ("GraphInterrupt", "GraphBubbleUp", "NodeInterrupt",
                                  "ParentCommand")


@contextmanager
def work_span(events: EventLog, run_id: str, name: str, *, actor_id: str = "system",
              agent: AgentSpec | None = None, **extra: Any) -> Iterator[SpanHandle]:
    """Open a span around a unit of work; see the module docstring."""
    parent = _current.get()
    parent_id = parent.id if parent is not None and parent.run_id == run_id else None
    actor = agent.id if agent is not None else actor_id
    payload = {"name": name, **_agent_fields(agent),
               **{k: v for k, v in extra.items() if v is not None}}
    try:
        started = events.emit(run_id, EventType.SPAN_STARTED, actor, payload=payload,
                              parent_event_id=parent_id)
    except Exception:  # noqa: BLE001
        _log.warning("could not open span %s", name, exc_info=True, extra={"run_id": run_id})
        yield SpanHandle(id="", run_id=run_id, name=name, actor_id=actor)
        return
    handle = SpanHandle(id=started.id, run_id=run_id, name=name, actor_id=actor,
                        agent_id=agent.id if agent is not None else None)
    token = _current.set(handle)
    try:
        yield handle
    except BaseException as exc:
        if _interrupt_like(exc):
            handle.fail("interrupted", outcome=handle.outcome or "waiting for the owner")
        elif handle.status == "ok":
            handle.fail("error", outcome=handle.outcome or type(exc).__name__, exc=exc)
        raise
    finally:
        _current.reset(token)
        _end(events, handle)


def _end(events: EventLog, h: SpanHandle) -> None:
    payload: dict[str, Any] = {
        "name": h.name, "status": h.status,
        "duration_ms": int((time.monotonic() - h.started) * 1000)}
    if h.outcome:
        payload["outcome"] = h.outcome[:200]
    if h.error_type:
        payload["error_type"] = h.error_type
    if h.error:
        payload["error"] = h.error
    try:
        events.emit(h.run_id, EventType.SPAN_ENDED, h.actor_id, payload=payload,
                    parent_event_id=h.id)
    except Exception:  # noqa: BLE001
        _log.warning("could not close span %s", h.name, exc_info=True,
                     extra={"run_id": h.run_id})
