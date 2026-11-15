"""Meeting mechanics. V3 stream S1 Meetings implements. Part C 2.10.

Signatures FROZEN: runtime/graph.py's meeting_node calls these. The node runs ONE round
per graph execution and calls interrupt() once for the human seat, so every function here
must be idempotent: the node re-runs from the top when the owner answers.

LLM calls for meeting speech use a side identity (agent copy with name/role
"<name>@meeting") through runtime.llm.governed_call: budget and gate still apply to the
real agent id, but scripted fake LLMs keep their main scripts untouched.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from aicorp.models.meeting import MeetingInfo

if TYPE_CHECKING:
    from aicorp.services import Services


def due_trigger(services: "Services", run_id: str) -> str | None:
    """The milestone trigger that should start a meeting now, or None. Each trigger in
    settings.meeting_triggers fires at most once per run:
    - "after_planning": org approved and no meeting held yet for it.
    - "first_build": a team agent's run_tests reported tests_ok=yes for the first time.
    - "before_delivery": the CEO declared done and the tester has not run yet."""
    raise NotImplementedError("V3 S1 Meetings")


def open_meeting(services: "Services", run_id: str, trigger: str) -> MeetingInfo:
    """Idempotent: return the open meeting for `trigger` if meeting.started exists without a
    meeting.decision; else emit meeting.started (actor CEO, payload: trigger, agenda,
    participant ids/names, max_rounds) and return it. Participants: CEO first, then the
    active non-protected agents at depth 1 (team leads); never tester or HR."""
    raise NotImplementedError("V3 S1 Meetings")


def run_round(services: "Services", run_id: str, meeting_id: str, round_no: int) -> None:
    """Idempotent: each participant who has not yet spoken in this round speaks once
    (round-robin, in order), seeing the agenda and the transcript so far. Emits
    meeting.message (actor agent, payload: meeting_id, round, text)."""
    raise NotImplementedError("V3 S1 Meetings")


def human_seat_prompt(services: "Services", run_id: str, meeting_id: str,
                      round_no: int) -> dict[str, Any]:
    """Idempotent: emit human.interrupt (kind "meeting", meeting_id, round) once and return
    the interrupt payload: {"kind": "meeting", "meeting_id", "trigger", "round",
    "max_rounds", "agenda", "transcript": [{"speaker", "round", "text"}]}."""
    raise NotImplementedError("V3 S1 Meetings")


def record_human(services: "Services", run_id: str, meeting_id: str, round_no: int,
                 answer: Any) -> None:
    """answer is {"say": text} or {"skip": true} (anything else = skip). Emits human.reply
    and, when the owner spoke, meeting.message (actor "owner")."""
    raise NotImplementedError("V3 S1 Meetings")


def close_meeting(services: "Services", run_id: str, meeting_id: str) -> str:
    """Idempotent: the CEO writes the decision from the transcript (owner input weighs in);
    emit meeting.decision (payload: meeting_id, trigger, decision) and send a "decision"
    memo to the CEO from "system". Returns the decision text."""
    raise NotImplementedError("V3 S1 Meetings")
