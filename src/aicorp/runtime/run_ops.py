"""Small run-level helpers shared by the graph nodes. S3 Runtime."""

from __future__ import annotations

import logging

from aicorp.config import Settings
from aicorp.models.events import Event, EventType
from aicorp.models.org import SYSTEM, AgentSpec
from aicorp.models.run import Run, RunStatus
from aicorp.services import Services

_log = logging.getLogger(__name__)

TERMINAL: frozenset[str] = frozenset({"finished", "failed", "halted"})


def latest_event(services: Services, run_id: str, type: EventType) -> Event | None:
    events = services.store.events.query(run_id, types=[type])
    return events[-1] if events else None


def agent_by_role(services: Services, run_id: str, role: str) -> AgentSpec | None:
    return next((a for a in services.store.list_agents(run_id) if a.role == role), None)


def stop_reason(services: Services, run_id: str) -> tuple[RunStatus, str] | None:
    """Why the run must stop now, or None. Kill switch first, then the company cap."""
    if services.store.is_killed(run_id):
        return "halted", "killswitch"
    if services.ledger.company_remaining(run_id) <= 0:
        return "failed", "company_budget_exceeded"
    return None


def end_run(
    services: Services, run_id: str, status: RunStatus, reason: str | None, *, actor_id: str = SYSTEM
) -> Run:
    """Set a terminal status once (store emits run.finished / run.failed)."""
    run = services.store.get_run(run_id)
    if run.status in TERMINAL:
        return run
    run = services.store.set_run_status(run_id, status, actor_id=actor_id, reason=reason)
    from aicorp.observability import tracing  # local: observability imports runtime

    tracing.on_run_end(services, run_id, status=str(status), reason=reason)  # never raises
    _release_run_resources(services, run_id, status, reason)  # V7
    return run


def _release_run_resources(services: Services, run_id: str, status: str,
                           reason: str | None) -> None:
    """V7: a run that ended (the kill switch included) loses its sandboxes and its project
    repo token. Never raises: ending a run must not depend on cleanup."""
    why = reason or status
    try:
        if services.sandboxes is not None:
            services.sandboxes.destroy_all(run_id, why)
    except Exception:  # noqa: BLE001
        _log.warning("sandbox cleanup failed for run %s", run_id, exc_info=True)
    try:
        repos = getattr(services, "repos", None)
        if repos is not None:
            repos.revoke_run(run_id, why)
    except Exception:  # noqa: BLE001
        _log.warning("repo token revoke failed for run %s", run_id, exc_info=True)


def phase_for(status: str) -> str:
    return "halted" if status == "halted" else "done"


def run_settings(settings: Settings, run: Run) -> Settings:
    """Settings whose company cap is this run's cap (start(budget_usd=...) may override the
    default), so role factories size agent budgets against the right number."""
    if settings.limits.company_budget_usd == run.company_budget_usd:
        return settings
    limits = settings.limits.model_copy(update={"company_budget_usd": run.company_budget_usd})
    return settings.model_copy(update={"limits": limits})
