"""Replay a run from its event log, with no LLM call. Part D V4 item 5. FROZEN (Phase 0):
the models and function signatures below; stream S4 implements the bodies.

The folding rules live in docs/event-stream.md and are shared with the UI's JavaScript
reducer (src/aicorp/ui/state.js): both must produce the same CompanySnapshot for the same
events (an integration test compares them on tests/fixtures/v4_*.events.json).
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Iterator
from typing import Any, Literal

from pydantic import BaseModel, Field

from aicorp.config import Settings
from aicorp.models.events import Event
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
    last_seq: int = 0
    event_count: int = 0


def apply(snap: CompanySnapshot, event: Event) -> CompanySnapshot:
    """Fold one event into the snapshot (in place) and return it. Pure: no I/O, no LLM.
    `activity` is NOT updated here (see with_activity)."""
    raise NotImplementedError


def with_activity(snap: CompanySnapshot) -> CompanySnapshot:
    """A copy with every agent's derived `activity` filled in (docs/event-stream.md 3)."""
    raise NotImplementedError


def snapshot(events: Iterable[Event], *, at_seq: int | None = None) -> CompanySnapshot:
    """Fold events (seq order) up to and including at_seq (None = all) and return the
    snapshot with activity filled in."""
    raise NotImplementedError


def frames(events: Iterable[Event]) -> Iterator[tuple[Event, CompanySnapshot]]:
    """(event, snapshot after it, with activity) for each event, for step-by-step replay."""
    raise NotImplementedError


def load_events(settings: Settings, run_id: str) -> list[Event]:
    """Every event of a run from the store, seq order. Opens no LLM client.
    Raises aicorp.errors.NotFound for an unknown run."""
    raise NotImplementedError


def cli_replay(args: argparse.Namespace, settings: Settings) -> int:
    """`aicorp replay <run_id> [--at SEQ] [--json] [--step]`: print the company as it was at
    SEQ (default: the end) — status, org with spend and activity, last memos, meetings,
    verdict — or the snapshot JSON; --step prints one line per event with the running
    status. No LLM call, no graph. Returns the process exit code."""
    raise NotImplementedError
