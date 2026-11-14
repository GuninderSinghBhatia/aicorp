"""Budget ledger. S2 Governance implements governance.contracts.Ledger. Part C 2.8."""

from __future__ import annotations

from aicorp.bus.contracts import Store
from aicorp.config import Settings


class BudgetLedger:
    def __init__(self, store: Store, settings: Settings) -> None:
        raise NotImplementedError("S2 Governance")
