"""Governance gate. S2 Governance implements governance.contracts.Gate. Part C 2.8."""

from __future__ import annotations

import threading

from aicorp.bus.contracts import Store
from aicorp.errors import Halted, NotFound, TurnAborted
from aicorp.governance.contracts import KillSwitch, Ledger
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import SYSTEM, AgentSpec


class GovernanceGate:
    def __init__(self, store: Store, ledger: Ledger, killswitch: KillSwitch) -> None:
        self.store = store
        self.ledger = ledger
        self.killswitch = killswitch
        self._lock = threading.Lock()
        self._agent_exceeded: set[str] = set()  # agent ids already reported
        self._company_exceeded: set[str] = set()  # run ids already reported

    def check(self, spec: AgentSpec) -> None:
        """Order (contract): kill -> retired -> agent budget -> company cap."""
        run_id = spec.run_id

        # 1. Kill switch wins over everything.
        if self.killswitch.is_engaged(run_id):
            raise Halted("killswitch")

        # 2. Retired: re-read the agent, the caller's spec may be stale.
        current = self.store.get_agent(spec.id)
        if current.status == "retired":
            raise TurnAborted("agent_retired")

        # 3. Agent budget.
        remaining = self.ledger.agent_remaining(current)
        if remaining <= 0:
            self._report_agent_exceeded(current, remaining)
            raise TurnAborted("agent_budget_exceeded")

        # 4. Company cap.
        cap = self.store.get_run(run_id).company_budget_usd
        spent = self.ledger.company_spent(run_id)
        if spent >= cap:
            self._report_company_exceeded(run_id, spent, cap)
            raise Halted("company_budget_exceeded")

    # ---- once-only reporting --------------------------------------------------------

    def _already_reported(self, run_id: str, scope: str, target_id: str | None) -> bool:
        """The event log is the truth, so a second gate instance (or a resumed process)
        does not report again."""
        from aicorp.governance.ledger import last_topup_seq

        for e in self.store.events.query(run_id, types=[EventType.BUDGET_EXCEEDED],
                                         after_seq=last_topup_seq(self.store, run_id)):
            if e.payload.get("scope") == scope and (target_id is None or e.target_id == target_id):
                return True
        return False

    def _report_agent_exceeded(self, spec: AgentSpec, remaining: float) -> None:
        with self._lock:
            if spec.id in self._agent_exceeded:
                return
            self._agent_exceeded.add(spec.id)
            if self._already_reported(spec.run_id, "agent", spec.id):
                return
            spent = spec.budget_usd - remaining
            self.store.events.emit(
                spec.run_id, EventType.BUDGET_EXCEEDED, SYSTEM, target_id=spec.id,
                payload={"scope": "agent", "agent_id": spec.id, "name": spec.name,
                         "spent": spent, "budget": spec.budget_usd})
            if self._is_agent(spec.reports_to):
                self.store.send_memo(Memo(
                    run_id=spec.run_id, kind="status", from_id=SYSTEM, to_id=spec.reports_to,
                    subject=f"Budget exhausted: {spec.name}",
                    body=(f"Agent '{spec.name}' ({spec.role}) has used ${spent:.4f} of its "
                          f"${spec.budget_usd:.4f} budget and can take no more turns. "
                          "Its open work needs to be reassigned or finished by someone else.")))

    def _report_company_exceeded(self, run_id: str, spent: float, cap: float) -> None:
        with self._lock:
            if run_id in self._company_exceeded:
                return
            self._company_exceeded.add(run_id)
            if self._already_reported(run_id, "company", None):
                return
            self.store.events.emit(run_id, EventType.BUDGET_EXCEEDED, SYSTEM,
                                   payload={"scope": "company", "spent": spent, "cap": cap})

    def forget(self, run_id: str, agent_ids: list[str]) -> None:
        """Budget pause: after a top-up, report a run or agent that runs out again."""
        with self._lock:
            self._company_exceeded.discard(run_id)
            for agent_id in agent_ids:
                self._agent_exceeded.discard(agent_id)

    def _is_agent(self, agent_id: str) -> bool:
        try:
            self.store.get_agent(agent_id)
        except NotFound:
            return False
        return True
