"""Cost forecast for a proposed org chart (V6 S2, Part D V6: "cost forecasting before
approval ('estimated cost for this org chart')"). FROZEN interface (Phase 0).

Called by the graph's ceo_plan right after org.proposed (pre-wired by the Lead): the
forecast is emitted as org.forecast (payload = Forecast.model_dump()) and shown to the
owner in the approval interrupt, the CLI approval screen and the UI approval dialog.

The forecast must be deterministic and cheap: NO LLM call. It may use the price table,
the roles' models, the run's limits, and history (eval results and finished runs' ledgers
in the store) to calibrate calls/tokens per seat. Acceptance (Part D V6): across the eval
set, actual spend falls inside [low_usd, high_usd] for most tasks ("a reasonable band");
S2 measures and records the hit rate.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from aicorp.models.org import OrgProposal
    from aicorp.models.run import Run
    from aicorp.services import Services


class SeatForecast(BaseModel):
    name: str
    role: str
    model: str
    expected_usd: float
    expected_calls: float


class Forecast(BaseModel):
    expected_usd: float
    low_usd: float
    high_usd: float
    cap_usd: float  # the run's company cap: spend can never exceed it
    basis: str  # e.g. "history: 42 finished runs" or "price table only (no history)"
    seats: list[SeatForecast] = Field(default_factory=list)


def forecast_org(services: Services, run: Run, proposal: OrgProposal) -> Forecast | None:
    """Forecast the run's cost for this proposal. None = no forecast (the graph then
    emits nothing). Must not raise (the graph also guards it)."""
    return None  # Phase 0 stub: V6 S2 implements
