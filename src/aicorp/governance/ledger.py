"""Budget ledger. S2 Governance implements governance.contracts.Ledger. Part C 2.8."""

from __future__ import annotations

import threading

from aicorp.bus.contracts import Store
from aicorp.config import Settings
from aicorp.models.budget import LedgerEntry, Usage
from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM, AgentSpec


class BudgetLedger:
    def __init__(self, store: Store, settings: Settings) -> None:
        self.store = store
        self.settings = settings
        self._lock = threading.Lock()
        self._warned: set[str] = set()  # run ids that already have a budget.warning

    def cost_of(self, model: str, usage: Usage) -> float:
        p = self.settings.price_for(model)
        return (usage.tokens_in * p.input_per_mtok + usage.tokens_out * p.output_per_mtok) / 1e6

    def charge(self, run_id: str, agent_id: str, model: str, usage: Usage) -> LedgerEntry:
        entry = self.store.add_ledger_entry(LedgerEntry(
            run_id=run_id, agent_id=agent_id, model=model, tokens_in=usage.tokens_in,
            tokens_out=usage.tokens_out, usd=self.cost_of(model, usage)))
        self._maybe_warn(run_id)
        return entry

    def _maybe_warn(self, run_id: str) -> None:
        # Lock: parallel agent turns may both cross the threshold on the same superstep.
        with self._lock:
            if run_id in self._warned:
                return
            cap = self.store.get_run(run_id).company_budget_usd
            fraction = self.settings.budget_warning_fraction
            spent = self.company_spent(run_id)
            if spent < fraction * cap:
                return
            self._warned.add(run_id)
            # The event log is the truth: another ledger instance (a resumed process) may
            # already have warned for this run.
            if self.store.events.query(run_id, types=[EventType.BUDGET_WARNING], limit=1):
                return
            self.store.events.emit(run_id, EventType.BUDGET_WARNING, SYSTEM,
                                   payload={"spent": spent, "cap": cap, "fraction": fraction})

    def agent_remaining(self, spec: AgentSpec) -> float:
        return spec.budget_usd - self.store.agent_spent(spec.id)

    def company_spent(self, run_id: str) -> float:
        return self.store.run_spent(run_id)

    def company_remaining(self, run_id: str) -> float:
        return self.store.get_run(run_id).company_budget_usd - self.company_spent(run_id)

    # V2: hierarchical budgets (team = sum of non-retired members' allocations).
    def team_spent(self, run_id: str, team: str) -> float:
        ids = {a.id for a in self.store.list_agents(run_id) if a.team == team}
        return sum(usd for aid, usd in self.store.spend_by_agent(run_id).items() if aid in ids)

    def team_budget(self, run_id: str, team: str) -> float:
        return sum(a.budget_usd for a in self.store.list_agents(run_id)
                   if a.team == team and a.status != "retired")
