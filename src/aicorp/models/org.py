"""Org models: Limits, AgentSpec, OrgProposal. FROZEN CONTRACT (Phase 0). Part C 2.2."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field
from ulid import ULID

from aicorp.models.persona import Persona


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
    # V2: superstep of the agent's last turn (HR idle detection). 0 = never ran.
    last_active_superstep: int = 0
    # How the agent sounds (style only; models/persona.py). HR sets it at hiring.
    persona: Persona | None = None


class RoleProposal(BaseModel):
    """One seat in the CEO's proposed org chart (data, not code)."""

    name: str = Field(description="Unique short name, e.g. 'planner'.")
    role: str = Field(description="Role key, e.g. 'planner', 'builder', 'fixer'.")
    team: str = "engineering"
    system_prompt: str = Field(description="Role-specific instructions for this agent.")
    tools: list[str]
    budget_usd: float = Field(gt=0)
    # V2: may this seat hire sub-agents (within limits) and how many.
    can_hire: bool = False
    max_children: int = Field(default=0, ge=0)
    persona: Persona | None = Field(default=None, description=(
        "How this seat sounds to colleagues: style only, never the work. Give every seat "
        "a different name and voice; HR fills in or replaces any that are missing or too "
        "alike."))


class VersionPlan(BaseModel):
    """One version of a project built in versions (work modes, 2026-12-04)."""

    name: str = Field(description="Short name, e.g. Basic, Standard, Advanced.")
    goal: str = Field(description="One line: what this version adds.")
    spec: str = Field(description="What this version must do, precise enough to test.")
    acceptance_criteria: list[str]


class TaskPlan(BaseModel):
    """One task of a tasks-mode run (work modes, 2026-12-04)."""

    title: str
    spec: str = Field(description="What the task must do, precise enough to test.")
    acceptance_criteria: list[str]
    depends_on: list[str] = Field(
        default_factory=list,
        description="Ids of tasks that must be finished first: T1, T2... by position in "
                    "the task list. Only real dependencies.")
    files: list[str] = Field(
        default_factory=list,
        description="Paths or globs this task will change, e.g. src/api/*.")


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
    # V3: for non-code deliverables (content templates) the tester scores the output
    # against this rubric. Shown to the owner at approval time.
    rubric: list[str] = Field(default_factory=list)
    # Work modes (2026-12-04): a roadmap for "in versions" projects (basic first, advanced
    # last) or the task list for "complete tasks" runs. Empty for one-shot projects.
    versions: list[VersionPlan] = Field(default_factory=list)
    tasks: list[TaskPlan] = Field(default_factory=list)


class HireRequest(BaseModel):
    """Arguments of the `hire` tool (V2). Part C 2.7. The new agent's parent is the caller;
    its budget is carved out of the caller's own budget."""

    name: str = Field(description="Unique short name for the new agent, e.g. 'intern1'.")
    role: str = Field(description="Role key, e.g. 'intern', 'researcher'.")
    team: str = Field(default="", description="Team; empty = the caller's team.")
    system_prompt: str
    tools: list[str] = Field(description="Must be a subset of the caller's own tools.")
    budget_usd: float = Field(gt=0, description="Carved from the caller's remaining budget.")
    can_hire: bool = False
    max_children: int = Field(default=0, ge=0)
    model: str = Field(default="", description="Empty = the default model for the role.")
    task_subject: str = Field(description="Subject of the first task memo to the new agent.")
    task_body: str = Field(description="Body of the first task memo (under 200 words).")
    persona: Persona | None = Field(default=None, description=(
        "Optional. Empty = HR gives the hire a toned-down version of your own style."))
