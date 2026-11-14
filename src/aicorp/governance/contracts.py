"""Governance contracts: Ledger, Gate, KillSwitch. FROZEN CONTRACT (Phase 0). Part C 2.8."""

from __future__ import annotations

from typing import Protocol

from aicorp.models.budget import LedgerEntry, Usage
from aicorp.models.org import AgentSpec


class KillSwitch(Protocol):
    def engage(self, run_id: str, *, actor_id: str = "owner", reason: str = "") -> None:
        """Set the run's kill flag in the DB (store.set_killed emits killswitch.engaged)
        and mirror it in memory. Works from another process: the DB flag is the truth."""
        ...

    def is_engaged(self, run_id: str) -> bool:
        """In-memory mirror OR a fresh DB read. Must see a kill made by another process."""
        ...


class Ledger(Protocol):
    def cost_of(self, model: str, usage: Usage) -> float:
        """Dollars from the settings price table (unknown model -> DEFAULT_PRICE)."""
        ...

    def charge(self, run_id: str, agent_id: str, model: str, usage: Usage) -> LedgerEntry:
        """Write a ledger row (store emits budget.charged). If this charge makes company
        spend cross settings.budget_warning_fraction of the cap for the first time in the
        run, also emit budget.warning (payload: spent, cap, fraction)."""
        ...

    def agent_remaining(self, spec: AgentSpec) -> float:
        """spec.budget_usd - spent by that agent."""
        ...

    def company_spent(self, run_id: str) -> float: ...

    def company_remaining(self, run_id: str) -> float:
        """run.company_budget_usd - company_spent."""
        ...


class Gate(Protocol):
    def check(self, spec: AgentSpec) -> None:
        """Run before EVERY LLM call and EVERY tool call. Checks, in this order:

        1. kill switch engaged for spec.run_id -> raise Halted("killswitch").
        2. spec (re-read from the store) status == "retired" -> raise TurnAborted("agent_retired").
        3. agent remaining budget <= 0 -> emit budget.exceeded (payload scope="agent"),
           send a "status" memo to spec.reports_to if it is an agent id (escalation),
           raise TurnAborted("agent_budget_exceeded").
        4. company spend >= 100% of cap -> emit budget.exceeded (payload scope="company"),
           raise Halted("company_budget_exceeded"). The runtime then marks the run failed.

        Returns None when the call may proceed. The escalation memo and budget.exceeded
        events are emitted at most once per agent / per run.
        """
        ...
