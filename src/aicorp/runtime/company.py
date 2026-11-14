"""Company facade used by the CLI. S3 Runtime implements. Part C 2.4.

RunReport and Company method signatures are FROZEN (S5 CLI depends on them).
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from aicorp.models.org import OrgProposal
from aicorp.models.run import RunStatus, Verdict
from aicorp.services import Services


class RunReport(BaseModel):
    run_id: str
    goal: str
    status: RunStatus
    awaiting_approval: bool
    proposal: OrgProposal | None = None  # pending proposal while awaiting approval, else approved
    verdict: Verdict | None = None  # latest test.verdict
    spent_usd: float
    cap_usd: float
    spend_by_agent: dict[str, float] = Field(default_factory=dict)  # agent NAME -> usd
    workspace: str
    failure_reason: str | None = None


class Company:
    """Owns the compiled graph and a SqliteSaver checkpointer at settings.checkpoint_path.
    thread_id == run_id. Safe to construct in a fresh process and resume a run."""

    def __init__(self, services: Services) -> None:
        raise NotImplementedError("S3 Runtime")

    def start(
        self, goal: str, *, budget_usd: float | None = None, template: str = "code_company"
    ) -> RunReport:
        """Create the run (store.create_run emits run.started), CEO agent and workspace,
        then run the graph until human_gate interrupts (awaiting_approval=True) or the run
        ends (e.g. halted during planning)."""
        raise NotImplementedError("S3 Runtime")

    def approve(self, run_id: str, *, approved: bool = True, note: str = "") -> RunReport:
        """Resume human_gate with Command(resume={"approved": ..., "note": ...}) and run
        until the graph finishes. Rejected -> run failed with reason "rejected_by_owner"."""
        raise NotImplementedError("S3 Runtime")

    def report(self, run_id: str) -> RunReport:
        raise NotImplementedError("S3 Runtime")
