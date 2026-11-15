"""Meeting model (V3). FROZEN CONTRACT (V3 Phase 0). Part C 2.10."""

from __future__ import annotations

from pydantic import BaseModel, Field

MEETING_TRIGGERS: tuple[str, ...] = ("after_planning", "first_build", "before_delivery")


class MeetingInfo(BaseModel):
    """A meeting lives in the event log (meeting.started / meeting.message /
    meeting.decision); this is the view of one meeting."""

    id: str  # the meeting.started event id
    run_id: str
    trigger: str  # one of MEETING_TRIGGERS
    agenda: str
    participant_ids: list[str] = Field(default_factory=list)  # agents, in speaking order
    max_rounds: int = 2
