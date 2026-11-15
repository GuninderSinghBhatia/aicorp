"""HR policies (deterministic). V2 stream S2 HR implements. Part C 2.8.

Signature FROZEN: the runtime's hr_check node calls apply_hr_policies after every
superstep. Deterministic code decides; the HR agent's LLM only writes reports.

Builder's call (idle clock): the superstep at which an agent went idle is written into the
agent.idle event's reason ("... idle at superstep N"), because set_agent_status records
only a reason. Retirement reads it back from the agent's latest agent.idle event. If that
text cannot be parsed, the idle superstep falls back to last_active_superstep +
idle_after_supersteps (the earliest superstep the agent could have gone idle), which is
exact for agents that went idle as soon as they were eligible.

V2 fix phase (G1): any non-protected, non-CEO agent may go idle, but only agents HIRED
during the run (stored depth >= 2, the depth at hire; org-chart seats sit at depth 1) are
retired for idleness, and never while they have an open thread: a requires_response memo
they sent or received with no later memo in that thread from its recipient. A finished
seat (e.g. the planner) therefore stays reachable for later questions. An idle agent with
new mail is set back to active, which the store records as agent.reactivated.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import SYSTEM, AgentSpec

if TYPE_CHECKING:
    from aicorp.services import Services

_log = logging.getLogger(__name__)

_IDLE_AT_RE = re.compile(r"idle at superstep (\d+)")


def _actor(services: "Services", run_id: str) -> str:
    """HR acts in its own name when the run has an HR agent, else as "system"."""
    hr = next((a for a in services.store.list_agents(run_id) if a.role == "hr"), None)
    return hr.id if hr is not None else SYSTEM


def _apply_freeze(services: "Services", run_id: str, actor: str) -> list[str]:
    s = services.settings
    run = services.store.get_run(run_id)
    cap = float(run.company_budget_usd)
    spent = float(services.ledger.company_spent(run_id))
    if not run.hiring_frozen and spent >= s.freeze_on_fraction * cap:
        reason = f"company spend ${spent:.4f} >= {s.freeze_on_fraction:.0%} of cap ${cap:.4f}"
        if services.store.set_hiring_frozen(run_id, True, actor_id=actor, reason=reason):
            return [f"freeze.on: {reason}"]
    elif run.hiring_frozen and spent < s.freeze_off_fraction * cap:
        reason = f"company spend ${spent:.4f} < {s.freeze_off_fraction:.0%} of cap ${cap:.4f}"
        if services.store.set_hiring_frozen(run_id, False, actor_id=actor, reason=reason):
            return [f"freeze.off: {reason}"]
    return []


def _idle_since(services: "Services", run_id: str, agents: list[AgentSpec]) -> dict[str, int]:
    """agent id -> superstep it last went idle, from the agent.idle events."""
    out: dict[str, int] = {}
    ids = {a.id for a in agents}
    for e in services.store.events.query(run_id, types=[EventType.AGENT_IDLE]):
        if e.target_id in ids:  # seq order: the latest idle event wins
            m = _IDLE_AT_RE.search(str(e.payload.get("reason", "")))
            if m:
                out[e.target_id] = int(m.group(1))
    return out


HIRED_MIN_DEPTH = 2  # stored depth at hire: CEO 0, org-chart seats 1, hires 2+


def _has_open_thread(memos: list[Memo], agent_id: str) -> bool:
    """True if a requires_response memo the agent sent or received has no later memo in
    the same thread from that memo's recipient (memos in creation order)."""
    for i, m in enumerate(memos):
        if not m.requires_response or agent_id not in (m.from_id, m.to_id):
            continue
        if not any(r.thread_id == m.thread_id and r.from_id == m.to_id for r in memos[i + 1:]):
            return True
    return False


def apply_hr_policies(services: "Services", run_id: str, superstep: int) -> list[str]:
    """Run after each superstep. Returns short log lines of what changed.
    1. Hiring freeze: company spend >= settings.freeze_on_fraction * cap -> freeze.on;
       freeze is lifted only when spend < settings.freeze_off_fraction * cap (hysteresis).
    2. Idle: an active, non-protected, non-CEO agent with no unread memos whose
       last_active_superstep <= superstep - settings.idle_after_supersteps -> idle.
       An idle agent that receives a memo becomes active again (agent.reactivated).
    3. Retire: an idle agent hired during the run (depth >= 2) with no open thread, idle
       for settings.retire_after_idle_supersteps more supersteps -> retired via
       services.hiring.retire (summary memo to the parent, budget refund). Seats of the
       approved org chart are never retired by policy.
    Protected agents (tester, HR) and the CEO are never idled or retired by policy."""
    s = services.settings
    store = services.store
    actor = _actor(services, run_id)
    log = _apply_freeze(services, run_id, actor)

    agents = [a for a in store.list_agents(run_id) if a.role != "ceo" and not a.protected]

    # Idle agents with new mail go back to work (the store emits agent.reactivated).
    still_idle: list[AgentSpec] = []
    for a in agents:
        if a.status != "idle":
            continue
        if store.unread_memos(a.id):
            store.set_agent_status(a.id, "active", actor_id=actor, reason="new memo")
            log.append(f"active: {a.name} (new memo)")
        else:
            still_idle.append(a)

    # Retire hired agents idle for M more supersteps with no open thread.
    retirable = [a for a in still_idle if a.depth >= HIRED_MIN_DEPTH]
    since = _idle_since(services, run_id, retirable)
    memos = store.list_memos(run_id) if retirable else []
    for a in retirable:
        idle_at = since.get(a.id, a.last_active_superstep + s.idle_after_supersteps)
        if superstep - idle_at < s.retire_after_idle_supersteps:
            continue
        if _has_open_thread(memos, a.id):
            continue
        if services.hiring is None:
            _log.warning("hr: cannot retire %s, no hiring policy wired", a.name)
            continue
        try:
            services.hiring.retire(a.id, actor_id=actor, reason="idle")
            log.append(f"retired: {a.name} (idle since superstep {idle_at})")
        except NotImplementedError:  # V2 S1 Hiring not merged yet
            _log.warning("hr: cannot retire %s, hiring.retire not implemented", a.name)
        except Exception:  # noqa: BLE001 - one failed retirement must not stop HR
            _log.exception("hr: retiring %s failed for run %s", a.name, run_id)

    # Active agents with no work for N supersteps go idle.
    for a in agents:
        if a.status != "active":
            continue
        if a.last_active_superstep > superstep - s.idle_after_supersteps:
            continue
        if store.unread_memos(a.id):
            continue
        reason = (f"no turn since superstep {a.last_active_superstep}, no unread memos; "
                  f"idle at superstep {superstep}")
        store.set_agent_status(a.id, "idle", actor_id=actor, reason=reason)
        log.append(f"idle: {a.name}")
    return log
