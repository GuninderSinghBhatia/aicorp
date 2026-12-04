"""Rooms: listening in on agents' chatter only when the owner asks to
(docs/agent-voice-and-meetings.md).

Two kinds of chatter are written to the event log, always (that is the transcript store):
- meeting.message: a line spoken in a strategy meeting. Its room is the meeting's id.
- agent.said: the short human-voice line an agent attached to a memo. Its room is "team"
  (the team chat), one per run.

With settings.meetings_listen_default False (the default), the office's event stream and
snapshot carry these events WITHOUT their text (`quiet`): the office still knows a meeting
is in session and who spoke, but no words reach the browser until the owner opens a room.
Opening a room streams that room alone (`room_stream`); closing it closes the stream.
Nothing is generated for listeners, so listening costs no tokens and never changes a
meeting. Past rooms replay from the same log (`room_lines`).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable, Iterable
from typing import TYPE_CHECKING, Any

from aicorp.models.events import Event, EventType
from aicorp.roles.personas import tts_of

if TYPE_CHECKING:
    from aicorp.bus.contracts import Store
    from aicorp.config import Settings

TEAM_ROOM = "team"
CHATTER = frozenset({EventType.MEETING_MESSAGE, EventType.AGENT_SAID})
TERMINAL = ("finished", "failed", "halted")
PING_S = 15.0
QUIET_HINT = "open the room to listen"


def room_of(event: Event) -> str | None:
    if event.type == EventType.MEETING_MESSAGE:
        mid = event.payload.get("meeting_id")
        return str(mid) if mid else None
    if event.type == EventType.AGENT_SAID:
        return str(event.payload.get("room") or TEAM_ROOM)
    return None


def quiet(event: Event) -> Event:
    """The event as the office sees it while nobody listens: chatter without its words."""
    if event.type not in CHATTER or "text" not in event.payload:
        return event
    payload = {k: v for k, v in event.payload.items() if k != "text"}
    payload["listen"] = QUIET_HINT
    return event.model_copy(update={"payload": payload})


def for_office(events: Iterable[Event], settings: Settings) -> list[Event]:
    """Events for the office page: quiet chatter unless the owner set listen_default."""
    if settings.meetings_listen_default:
        return list(events)
    return [quiet(e) for e in events]


def voices(store: Store, run_id: str) -> dict[str, dict[str, Any]]:
    """Agent name -> {"persona_name", "pitch", "rate"} for the room's speakers."""
    out: dict[str, dict[str, Any]] = {}
    for a in store.list_agents(run_id):
        tts = tts_of(a.persona)
        out[a.name] = {"persona_name": a.persona.name if a.persona else a.name,
                       **(tts or {})}
    return out


def _line(event: Event, who: dict[str, dict[str, Any]]) -> dict[str, Any]:
    p = event.payload
    speaker = str(p.get("speaker") or ("owner" if event.actor_id == "owner" else ""))
    v = who.get(speaker, {})
    line: dict[str, Any] = {
        "seq": event.seq, "ts": event.ts.isoformat(), "room": room_of(event),
        "speaker": speaker,
        "persona_name": str(p.get("persona_name") or v.get("persona_name") or speaker),
        "text": str(p.get("text") or ""),
    }
    if event.type == EventType.MEETING_MESSAGE:
        line["round"] = p.get("round")
    else:
        line["to"] = list(p.get("to") or [])
    if "pitch" in v:
        line["voice"] = {"pitch": v["pitch"], "rate": v["rate"]}
    return line


def room_lines(events: Iterable[Event], room_id: str,
               who: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    who = who or {}
    return [_line(e, who) for e in events if e.type in CHATTER and room_of(e) == room_id]


def list_rooms(events: Iterable[Event], run_status: str) -> list[dict[str, Any]]:
    """The run's rooms, newest meeting first, team chat last. `live` = talk is going on now
    (a meeting in session, or the team chat of a run still working): the office shows it
    as a dot. Line counts only; no words."""
    ended = run_status in TERMINAL
    meetings: dict[str, dict[str, Any]] = {}
    team = {"id": TEAM_ROOM, "kind": "team", "title": "Team chat", "live": not ended,
            "lines": 0, "last_seq": 0}
    for e in events:
        if e.type == EventType.MEETING_STARTED:
            meetings[e.id] = {"id": e.id, "kind": "meeting",
                              "title": str(e.payload.get("agenda") or "Meeting"),
                              "trigger": e.payload.get("trigger"), "live": not ended,
                              "lines": 0, "last_seq": e.seq or 0}
        elif e.type == EventType.MEETING_DECISION:
            m = meetings.get(str(e.payload.get("meeting_id") or ""))
            if m is not None:
                m["live"] = False
        elif e.type in CHATTER:
            room = room_of(e)
            target = team if room == TEAM_ROOM else meetings.get(room or "")
            if target is not None:
                target["lines"] += 1
                target["last_seq"] = e.seq or target["last_seq"]
    return [*reversed(list(meetings.values())), team]


def known_room(events: Iterable[Event], room_id: str) -> bool:
    return room_id == TEAM_ROOM or any(
        e.type == EventType.MEETING_STARTED and e.id == room_id for e in events)


def _frame(event: str, data: Any, event_id: int | None = None) -> str:
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data)}\n\n"


async def room_stream(store: Store, run_id: str, room_id: str, after_seq: int,
                      poll_interval_s: float,
                      busy: Callable[[str], bool] | None = None) -> AsyncIterator[str]:
    """SSE for one open room: `line` frames (backlog after after_seq, then live), `closed`
    when the meeting ends, `end` when the run is over. The office opens this only while the
    owner has the room open; closing the room closes the connection."""
    last = after_seq
    last_sent = time.monotonic()
    closed_sent = False
    while True:
        batch = await asyncio.to_thread(store.events.query, run_id, after_seq=last)
        who = await asyncio.to_thread(voices, store, run_id) if batch else {}
        for e in batch:
            last = e.seq or last
            if e.type in CHATTER and room_of(e) == room_id:
                yield _frame("line", _line(e, who), last)
                last_sent = time.monotonic()
            elif (e.type == EventType.MEETING_DECISION and room_id != TEAM_ROOM
                  and e.payload.get("meeting_id") == room_id and not closed_sent):
                closed_sent = True
                yield _frame("closed", {"decision": e.payload.get("decision")}, last)
                return  # the meeting is over; its transcript stays replayable
        if batch:
            continue
        run = await asyncio.to_thread(store.get_run, run_id)
        if run.status in TERMINAL and not (busy is not None and busy(run_id)):
            rest = await asyncio.to_thread(store.events.query, run_id, after_seq=last)
            if not rest:
                yield _frame("end", {"status": run.status})
                return
            continue
        if time.monotonic() - last_sent >= PING_S:
            yield _frame("ping", {})
            last_sent = time.monotonic()
        await asyncio.sleep(poll_interval_s)
