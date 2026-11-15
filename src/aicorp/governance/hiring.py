"""Hiring and retirement. V2 stream S1 Hiring implements governance.contracts.HiringPolicy.
Part C 2.7. Tests first; property tests prove no hire sequence exceeds max_agents,
max_depth or the company cap."""

from __future__ import annotations

from aicorp.bus.contracts import Store
from aicorp.config import Settings
from aicorp.governance.contracts import Ledger
from aicorp.models.org import AgentSpec, HireRequest


class HiringManager:
    def __init__(self, store: Store, ledger: Ledger, settings: Settings) -> None:
        self.store, self.ledger, self.settings = store, ledger, settings

    def check(self, caller: AgentSpec, req: HireRequest) -> None:
        raise NotImplementedError("V2 S1 Hiring")

    def hire(self, caller: AgentSpec, req: HireRequest) -> AgentSpec:
        raise NotImplementedError("V2 S1 Hiring")

    def retire(self, agent_id: str, *, actor_id: str, reason: str) -> AgentSpec:
        raise NotImplementedError("V2 S1 Hiring")
