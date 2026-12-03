"""Budget ledger. S2 Governance implements governance.contracts.Ledger. Part C 2.8.

The company cap is a hard cap by reservation: before every LLM call, governed_call
reserves the call's worst-case cost (reserve), then charges the actual usage and releases
the hold (settle), or just releases it when the call failed (release). Reservations live in
memory under one lock per ledger instance (one process runs a run), so parallel agent turns
cannot all pass on the same headroom.
"""

from __future__ import annotations

import threading

from aicorp.bus.contracts import Store
from aicorp.config import Settings
from aicorp.errors import Halted, TurnAborted
from aicorp.governance.contracts import Reservation
from aicorp.models.budget import LedgerEntry, Usage
from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM, AgentSpec


def last_topup_seq(store: Store, run_id: str) -> int:
    """Seq of the run's latest budget.topped_up (0 = never topped up). Once-only budget
    events (warning, exceeded) count only after it: a run the owner topped up can warn and
    run out again."""
    events = store.events.query(run_id, types=[EventType.BUDGET_TOPPED_UP])
    return (events[-1].seq or 0) if events else 0


class BudgetLedger:
    def __init__(self, store: Store, settings: Settings) -> None:
        self.store = store
        self.settings = settings
        self._lock = threading.Lock()  # once-only event bookkeeping
        # Guards reservations AND every ledger write, so check-and-hold is atomic.
        self._res_lock = threading.RLock()
        self._warned: set[str] = set()  # run ids that already have a budget.warning
        self._company_reported: set[str] = set()  # run ids with a company budget.exceeded
        self._reservations: dict[str, Reservation] = {}
        self._agent_exhausted: set[str] = set()  # agent ids that cannot afford one call
        self._run_exhausted: set[str] = set()  # run ids refused by the company cap

    def cost_of(self, model: str, usage: Usage) -> float:
        p = self.settings.price_for(model)
        return (usage.tokens_in * p.input_per_mtok + usage.tokens_out * p.output_per_mtok) / 1e6

    def charge(self, run_id: str, agent_id: str, model: str, usage: Usage) -> LedgerEntry:
        return self._write(run_id, agent_id, model, usage, self.cost_of(model, usage))

    def _write(self, run_id: str, agent_id: str, model: str, usage: Usage,
               usd: float, release: Reservation | None = None) -> LedgerEntry:
        with self._res_lock:
            if release is not None and release.id not in self._reservations:
                raise ValueError(f"reservation {release.id} is not outstanding")
            entry = self.store.add_ledger_entry(LedgerEntry(
                run_id=run_id, agent_id=agent_id, model=model, tokens_in=usage.tokens_in,
                tokens_out=usage.tokens_out, usd=usd))
            if release is not None:
                del self._reservations[release.id]
        self._maybe_warn(run_id)
        return entry

    # ---- reservations -----------------------------------------------------------------

    def reserve(self, run_id: str, agent_id: str, usd: float) -> Reservation:
        with self._res_lock:
            spec = self.store.get_agent(agent_id)
            agent_free = spec.budget_usd - self.store.agent_spent(agent_id)
            agent_held = sum(r.usd for r in self._reservations.values() if r.agent_id == agent_id)
            if agent_free - agent_held < usd:
                if agent_free < usd:
                    self._agent_exhausted.add(agent_id)
                raise TurnAborted("agent_budget_exceeded")
            cap = self.store.get_run(run_id).company_budget_usd
            spent = self.company_spent(run_id)
            held = sum(r.usd for r in self._reservations.values() if r.run_id == run_id)
            if cap - spent - held >= usd:
                reservation = Reservation(run_id=run_id, agent_id=agent_id, usd=usd)
                self._reservations[reservation.id] = reservation
                return reservation
            self._run_exhausted.add(run_id)
        self._report_company_exceeded(run_id, spent=spent, reserved=held, requested=usd, cap=cap)
        raise Halted("company_budget_exceeded")

    def settle(self, reservation: Reservation, model: str, usage: Usage) -> LedgerEntry:
        if usage.tokens_in == 0 and usage.tokens_out == 0:
            usd = reservation.usd  # no usage reported: charge the worst case, never free
        else:
            usd = self.cost_of(model, usage)
        return self._write(reservation.run_id, reservation.agent_id, model, usage, usd,
                           release=reservation)

    def charge_sandbox(self, agent_id: str, seconds: float, *, kind: str = "docker",
                       run_id: str | None = None,
                       reservation: Reservation | None = None) -> LedgerEntry | None:
        """V7: bill `seconds` of sandbox runtime to an agent at settings.sandbox_usd_per_second
        as a budget.charged entry (model "sandbox", zero tokens) plus a sandbox.charged event.
        Only DOCKER sandboxes are billed (the subprocess dev fallback is free): returns None
        for any other kind, for a zero rate and for zero seconds. With a `reservation` (held
        before the command ran) the charge is clamped to the hold, so the cap check made at
        reservation time still holds, and the hold is released."""
        rate = self.settings.sandbox_usd_per_second
        if kind != "docker" or rate <= 0 or seconds <= 0:
            if reservation is not None:
                self.release(reservation)
            return None
        usd = seconds * rate
        if reservation is not None:
            usd = min(usd, reservation.usd)
        rid = run_id or self.store.get_agent(agent_id).run_id
        entry = self._write(rid, agent_id, "sandbox", Usage(), usd, release=reservation)
        self.store.events.emit(rid, EventType.SANDBOX_CHARGED, agent_id, payload={
            "seconds": round(seconds, 3), "usd": usd, "kind": kind, "owner": agent_id})
        return entry

    def release(self, reservation: Reservation) -> None:
        with self._res_lock:
            self._reservations.pop(reservation.id, None)

    def agent_reserved(self, agent_id: str) -> float:
        """Dollars currently held by outstanding reservations of one agent (an in-flight
        LLM call). Retirement keeps this much of the agent's budget so the call can settle."""
        with self._res_lock:
            return sum(r.usd for r in self._reservations.values() if r.agent_id == agent_id)

    def reserved(self, run_id: str) -> float:
        """Dollars currently held by outstanding reservations of the run."""
        with self._res_lock:
            return sum(r.usd for r in self._reservations.values() if r.run_id == run_id)

    # ---- once-only events -------------------------------------------------------------

    def _report_company_exceeded(self, run_id: str, *, spent: float, reserved: float,
                                 requested: float, cap: float) -> None:
        with self._lock:
            if run_id in self._company_reported:
                return
            self._company_reported.add(run_id)
            # The event log is the truth: the gate (or another process) may have reported.
            for e in self.store.events.query(run_id, types=[EventType.BUDGET_EXCEEDED],
                                             after_seq=last_topup_seq(self.store, run_id)):
                if e.payload.get("scope") == "company":
                    return
            self.store.events.emit(run_id, EventType.BUDGET_EXCEEDED, SYSTEM, payload={
                "scope": "company", "spent": spent, "cap": cap, "reserved": reserved,
                "requested": requested})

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
            if self.store.events.query(run_id, types=[EventType.BUDGET_WARNING],
                                       after_seq=last_topup_seq(self.store, run_id), limit=1):
                return
            self.store.events.emit(run_id, EventType.BUDGET_WARNING, SYSTEM,
                                   payload={"spent": spent, "cap": cap, "fraction": fraction})

    def forget(self, run_id: str, agent_ids: list[str]) -> None:
        """Budget pause: the owner added money. Drop this process's "exhausted" and
        "already reported" marks for the run and those agents, so they can work (and warn,
        and run out) again."""
        with self._res_lock, self._lock:
            self._run_exhausted.discard(run_id)
            self._company_reported.discard(run_id)
            self._warned.discard(run_id)
            for agent_id in agent_ids:
                self._agent_exhausted.discard(agent_id)

    # ---- reads ------------------------------------------------------------------------

    def agent_remaining(self, spec: AgentSpec) -> float:
        remaining = spec.budget_usd - self.store.agent_spent(spec.id)
        return min(remaining, 0.0) if spec.id in self._agent_exhausted else remaining

    def company_spent(self, run_id: str) -> float:
        return self.store.run_spent(run_id)

    def company_remaining(self, run_id: str) -> float:
        remaining = self.store.get_run(run_id).company_budget_usd - self.company_spent(run_id)
        return min(remaining, 0.0) if run_id in self._run_exhausted else remaining

    # V2: hierarchical budgets (team = sum of non-retired members' allocations).
    def team_spent(self, run_id: str, team: str) -> float:
        ids = {a.id for a in self.store.list_agents(run_id) if a.team == team}
        return sum(usd for aid, usd in self.store.spend_by_agent(run_id).items() if aid in ids)

    def team_budget(self, run_id: str, team: str) -> float:
        return sum(a.budget_usd for a in self.store.list_agents(run_id)
                   if a.team == team and a.status != "retired")
