"""HR agent (protected, outside the CEO subtree). V2 stream S2 HR implements.
Signatures FROZEN (runtime calls them)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from aicorp.config import Settings
from aicorp.models.org import AgentSpec

if TYPE_CHECKING:
    from aicorp.services import Services


def hr_agent_spec(run_id: str, settings: Settings) -> AgentSpec:
    """HR: role "hr", name "hr", team "hr", protected=True, parent None, reports_to
    "owner", depth 0, tools ROLE_TOOLS["hr"] (none), cheap model, small budget share
    from the template (key `hr`)."""
    raise NotImplementedError("V2 S2 HR")


def payroll_numbers(services: "Services", run_id: str) -> dict[str, object]:
    """Deterministic payroll: spend and budget per team and per agent, top spenders,
    idle/retired agents, freeze state, company spend vs cap."""
    raise NotImplementedError("V2 S2 HR")


def maybe_payroll_report(services: "Services", run_id: str, superstep: int, *,
                         final: bool = False) -> str | None:
    """Every settings.payroll_every_supersteps supersteps (and once when final=True):
    payroll_numbers -> one governed_call as the HR agent to write a short report ->
    emit hr.report (payload: numbers + text). If the HR agent is out of budget, emit
    the report with the numbers only. Returns the report text, or None if not due."""
    raise NotImplementedError("V2 S2 HR")
