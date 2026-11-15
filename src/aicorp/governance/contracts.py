"""Governance contracts: Ledger, Gate, KillSwitch. FROZEN CONTRACT (Phase 0). Part C 2.8."""

from __future__ import annotations

from typing import Protocol

from aicorp.models.budget import LedgerEntry, Usage
from aicorp.models.org import AgentSpec, HireRequest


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

    # V2: hierarchical budgets. A team's budget is the sum of its non-retired members'
    # allocations; allocations are carved from parents, so the tree never exceeds the cap.
    def team_spent(self, run_id: str, team: str) -> float: ...

    def team_budget(self, run_id: str, team: str) -> float: ...


class HiringPolicy(Protocol):
    """V2. Part C 2.7. Implemented by governance/hiring.py (stream S1 Hiring)."""

    def check(self, caller: AgentSpec, req: HireRequest) -> None:
        """Raise aicorp.errors.HireDenied(reason) if ANY rule fails, else return:
        - "cannot_hire": caller.can_hire is False
        - "max_children": caller already has >= caller.max_children non-retired children
        - "max_depth": caller.depth + 1 > limits.max_depth
        - "max_agents": non-retired agents in the run >= limits.max_agents
        - "hiring_freeze": run.hiring_frozen
        - "budget": req.budget_usd > caller's remaining budget * (1 - hire_reserve_fraction)
        - "tools_not_subset": req.tools not a subset of caller.tools, or contains a
          CEO-only tool
        - "name_taken": name already used in the run, or a reserved name
          (ceo, tester, hr, owner, system), or starts with "team:"
        Read-only: emits nothing (the registry emits tool.denied)."""
        ...

    def hire(self, caller: AgentSpec, req: HireRequest) -> AgentSpec:
        """Atomically (one lock for the whole check-and-insert, so parallel hires cannot
        both pass a limit): check(); carve req.budget_usd out of the caller
        (store.set_agent_budget -> budget.allocated); add the child (store.add_agent ->
        agent.hired; parent = reports_to = caller, depth = caller.depth + 1, team =
        req.team or caller.team, model = req.model or settings.model_for_role(req.role));
        send the first task memo from the caller (memo.sent). Returns the new AgentSpec."""
        ...

    def retire(self, agent_id: str, *, actor_id: str, reason: str) -> AgentSpec:
        """Retire an agent (never a protected one, never the CEO -> raises ToolDenied).
        Order: write the retirement summary memo to the parent (what the agent knew:
        artifacts it wrote, open threads, last memos); set status retired (agent.retired);
        refund its unspent budget to the parent (budget.allocated on both). Children of a
        retired agent are re-parented to the retired agent's parent (builder's call)."""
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
