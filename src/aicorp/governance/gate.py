"""Governance gate. S2 Governance implements governance.contracts.Gate. Part C 2.8."""

from __future__ import annotations

from aicorp.bus.contracts import Store
from aicorp.governance.contracts import KillSwitch, Ledger


class GovernanceGate:
    def __init__(self, store: Store, ledger: Ledger, killswitch: KillSwitch) -> None:
        raise NotImplementedError("S2 Governance")
