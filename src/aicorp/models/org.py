"""Org models: Limits, AgentSpec, OrgProposal. FROZEN CONTRACT (Phase 0). Part C 2.2."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field
from ulid import ULID


def new_id() -> str:
    """All ids are ULID strings (sortable by creation time)."""
    return str(ULID())


def utcnow() -> datetime:
    return datetime.now(UTC)


OWNER = "owner"  # pseudo-actor id for the human client
SYSTEM = "system"  # pseudo-actor id for deterministic runtime/governance code

AgentStatus = Literal["active", "idle", "retired"]


class Limits(BaseModel):
    max_depth: int = 2
    max_agents: int = 12
    max_children_per_agent: int = 4
    company_budget_usd: float
    max_steps_per_agent_turn: int = 15
    max_supersteps: int = 60
    max_tester_retries: int = 3


class AgentSpec(BaseModel):
    """One agent is one row. The generic worker node runs any AgentSpec."""

    id: str = Field(default_factory=new_id)
    run_id: str  # V1: company_id == run_id
    name: str  # unique within a run, e.g. "planner"; agents address memos by name
    role: str  # "ceo", "planner", "builder", "fixer", "tester", ...
    team: str
    parent_id: str | None  # None for CEO and tester
    reports_to: str  # agent id, or "owner" (CEO, tester)
    system_prompt: str
    tools: list[str]  # allowlist of tool names
    model: str  # "provider:model"
    budget_usd: float
    can_hire: bool = False
    max_children: int = 0
    depth: int  # CEO = 0, CEO's reports = 1, ...; tester = 0 (outside CEO subtree)
    protected: bool = False  # tester, HR: cannot be retired or touched by company agents
    status: AgentStatus = "active"
    created_at: datetime = Field(default_factory=utcnow)
    last_active_at: datetime = Field(default_factory=utcnow)


class RoleProposal(BaseModel):
    """One seat in the CEO's proposed org chart (data, not code)."""

    name: str = Field(description="Unique short name, e.g. 'planner'.")
    role: str = Field(description="Role key, e.g. 'planner', 'builder', 'fixer'.")
    team: str = "engineering"
    system_prompt: str = Field(description="Role-specific instructions for this agent.")
    tools: list[str]
    budget_usd: float = Field(gt=0)


class OrgProposal(BaseModel):
    """What ceo_plan produces and the owner approves at human_gate.

    The tester is NOT part of the proposal: apply_org always adds it, outside the CEO
    subtree, so the CEO cannot shape or omit it.
    """

    roles: list[RoleProposal]
    spec: str = Field(description="What to build, precise enough to test against.")
    acceptance_criteria: list[str]
    test_command: str = Field(
        default="python -m pytest -q -p no:cacheprovider",
        description="Command the tester runs in the workspace; exit code 0 means pass.",
    )
