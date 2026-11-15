"""HR policies (deterministic). V2 stream S2 HR implements. Part C 2.8.

Signature FROZEN: the runtime's hr_check node calls apply_hr_policies after every
superstep. Deterministic code decides; the HR agent's LLM only writes reports.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aicorp.services import Services


def apply_hr_policies(services: "Services", run_id: str, superstep: int) -> list[str]:
    """Run after each superstep. Returns short log lines of what changed.
    1. Hiring freeze: company spend >= settings.freeze_on_fraction * cap -> freeze.on;
       freeze is lifted only when spend < settings.freeze_off_fraction * cap (hysteresis).
    2. Idle: an active, non-protected, non-CEO agent with no unread memos whose
       last_active_superstep <= superstep - settings.idle_after_supersteps -> idle.
       An idle agent that receives a memo becomes active again (no event).
    3. Retire: idle for settings.retire_after_idle_supersteps more supersteps -> retired
       via services.hiring.retire (summary memo to the parent, budget refund).
    Protected agents (tester, HR) and the CEO are never idled or retired by policy."""
    raise NotImplementedError("V2 S2 HR")
