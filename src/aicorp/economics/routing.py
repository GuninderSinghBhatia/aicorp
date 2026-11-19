"""Per-role model routing tuned from eval data (V6 S2). FROZEN interface (Phase 0).

`aicorp routing suggest` reads stored eval results (and their run ledgers) and proposes a
role -> model table: for each role, the cheapest model whose eval pass rate is within
`max_pass_drop` of the best model seen for that role. `aicorp routing apply` writes it to
<home>/routing.json; Settings.from_env loads that file (when present) into
settings.role_models, below explicit AICORP_MODEL_* env vars.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from aicorp.config import Settings
    from aicorp.services import Services


class RoleChoice(BaseModel):
    role: str
    model: str
    pass_rate: float | None = None
    mean_usd: float | None = None
    samples: int = 0
    reason: str = ""


class RoutingTable(BaseModel):
    choices: list[RoleChoice] = Field(default_factory=list)
    created_at: str = ""
    source: str = ""  # e.g. "eval runs 01ABC.., 01DEF.."

    def role_models(self) -> dict[str, str]:
        return {c.role: c.model for c in self.choices}


def routing_path(settings: Settings) -> Path:
    return settings.home / "routing.json"


def suggest_routing(services: Services, *, max_pass_drop: float = 0.05) -> RoutingTable:
    raise NotImplementedError("V6 S2 implements suggest_routing")


def save_routing(settings: Settings, table: RoutingTable) -> Path:
    raise NotImplementedError("V6 S2 implements save_routing")


def load_routing(settings: Settings) -> RoutingTable | None:
    """The saved table, or None when there is none (or it is unreadable)."""
    return None  # Phase 0 stub


def cmd_routing(args: Any, settings: Settings) -> int:
    """`aicorp routing [show|suggest|apply]`."""
    raise NotImplementedError("V6 S2 implements cmd_routing")
