"""Tracing hooks (V5). FROZEN signatures (Phase 0); S3 implements with OpenTelemetry.

Call sites already wired by the Lead: runtime/agent_turn.py wraps each turn in
span("agent_turn", run_id=, agent_id=, agent_name=, role=); runtime/llm.py governed_call wraps
each call in span("llm.call", run_id=, agent_id=, model=) and calls after_llm_call once the
call settled. setup(settings) is called once by build_services. One trace per run: S3
derives a deterministic trace id from run_id. Exporter per settings.otel_exporter.
Every function here must be cheap when tracing is off and must never raise into callers.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aicorp.config import Settings
    from aicorp.models.org import AgentSpec
    from aicorp.services import Services


def setup(settings: "Settings") -> None:
    return None


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[None]:
    yield None


def after_llm_call(services: "Services", agent: "AgentSpec", *, model: str, tokens_in: int,
                   tokens_out: int, cost_usd: float, error: str | None = None) -> None:
    """Metrics + alerts hook (S3: per agent/team/run counters; when run spend passes
    settings.spend_alert_fraction of its cap, emit ONE alert.raised event per run)."""
    return None
