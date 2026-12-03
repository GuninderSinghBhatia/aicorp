"""LangGraph state. FROZEN CONTRACT (Phase 0). Part C 2.4.

State holds pointers only; content lives in the DB.
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, Literal, TypedDict

Phase = Literal["planning", "building", "testing", "meeting", "done", "halted"]


class CompanyState(TypedDict, total=False):
    run_id: str
    goal: str
    phase: Phase
    superstep: int
    pending_agent_ids: list[str]
    last_verdict_id: str | None
    idle_nudges: int
    # Parallel agent_turn nodes each append one short line; reducer concatenates.
    turn_log: Annotated[list[str], operator.add]
    # V3: the meeting in progress: {"trigger", "id", "round", "max_rounds"} or None.
    meeting: dict[str, Any] | None
    # Budget pause (2026-12-03): why the run waits for the owner's money and the node to go
    # back to after a top-up: {"reason", "resume", "agent_ids"} or None.
    budget_pause: dict[str, Any] | None


class AgentTurnInput(TypedDict):
    """Payload of Send("agent_turn", ...)."""

    run_id: str
    agent_id: str
    superstep: int  # V2: stamped on the agent (HR idle detection)
