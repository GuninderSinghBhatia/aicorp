"""Run, artifact and verdict models. FROZEN CONTRACT (Phase 0)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from aicorp.models.org import OrgProposal, new_id, utcnow

RunStatus = Literal["planning", "awaiting_approval", "running", "finished", "failed", "halted"]


class Run(BaseModel):
    id: str = Field(default_factory=new_id)
    goal: str
    template: str = "code_company"
    company_budget_usd: float
    status: RunStatus = "planning"
    killed: bool = False
    # Frozen at org.approved; the tester reads only this, never team memos.
    approved_proposal: OrgProposal | None = None
    done_declared: bool = False
    tester_attempts: int = 0
    superstep: int = 0  # V2: mirrored from graph state for HR policies and the CLI
    hiring_frozen: bool = False  # V2: HR hiring freeze (freeze.on / freeze.off)
    failure_reason: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None


class Artifact(BaseModel):
    id: str = Field(default_factory=new_id)
    run_id: str
    path: str  # workspace-relative, forward slashes
    sha256: str
    author_id: str
    created_at: datetime = Field(default_factory=utcnow)


class Verdict(BaseModel):
    """Payload of a test.verdict event. Lives only in the append-only event log, so no
    agent tool can edit or delete it."""

    passed: bool
    exit_code: int  # real exit code of the deterministic test command
    test_command: str
    output_tail: str  # last part of real test output
    review_passed: bool  # LLM review against acceptance criteria (after deterministic checks)
    failures: list[str] = Field(default_factory=list)
    attempt: int
    # V3
    kind: str = "code"  # "code" (tests, build, lint) or "rubric" (non-code deliverables)
    checks: dict[str, int] = Field(default_factory=dict)  # check name -> REAL exit code
    scores: dict[str, int] = Field(default_factory=dict)  # rubric item -> 0..5
    # V7: the workspace HEAD commit and branch the verdict is about (a merge must match it)
    commit: str | None = None
    branch: str | None = None
    tree: str | None = None  # git tree hash of the work tree the tester tested (merge gate)
