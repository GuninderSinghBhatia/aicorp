"""Budget pause and top-up (2026-12-03).

When a run's money runs out, the run waits for the owner instead of failing (with
settings.budget_pause; on for the CLI and the server). Four ways it can run out:

- company_cap: the company has spent its whole cap (the gate or the ledger said
  Halted("company_budget_exceeded"));
- agents_out_of_budget: nobody can take a turn, and the agents with unread memos have
  each used their own budget (before this, the run failed as "stalled");
- tester_out_of_budget: the independent tester used its budget before its verdict;
- ceo_out_of_budget: the CEO used its budget while planning.

The owner answers with an amount or stops. A top-up raises the company cap
(budget.topped_up) and gives the same amount to the agents that ran out, in proportion to
their budgets (budget.allocated each), or to every working agent when the company cap was
the limit. Company >= sum of agent budgets still holds, because both grow by the same
amount. Stopping ends the run as failed, with the reason the run would have failed with
before this change.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from aicorp.models.events import EventType
from aicorp.models.org import OWNER, AgentSpec

if TYPE_CHECKING:
    from aicorp.services import Services

MAX_RUN_BUDGET_USD = 1000.0  # same ceiling as a new run (api.schemas.MAX_BUDGET_USD)
MIN_SUGGESTED_USD = 0.5

REASON_TEXT: dict[str, str] = {
    # An agent stops when what it has left cannot cover its next call at worst (the ledger
    # reserves that much first), so "out of budget" can come before every cent is spent.
    "company_cap": "The company has too little budget left for the next step.",
    "agents_out_of_budget": ("Every agent with work waiting has too little of its own "
                             "budget left for its next step."),
    "tester_out_of_budget": ("The independent tester has too little budget left to finish "
                             "its verdict."),
    "ceo_out_of_budget": "The CEO has too little budget left to plan the company.",
}
# The failure reason when the owner stops: what the run failed with before budget pauses.
STOP_REASON: dict[str, str] = {
    "company_cap": "company_budget_exceeded",
    "agents_out_of_budget": "budget_exhausted",
    "tester_out_of_budget": "tester_agent_budget_exceeded",
    "ceo_out_of_budget": "agent_budget_exceeded",
}


def budget_blocked_agents(services: Services, run_id: str) -> list[AgentSpec]:
    """Active, non-protected agents with unread memos whose own budget is used up (the
    dispatcher skips them, so their work waits)."""
    store = services.store
    agents = {a.id: a for a in store.list_agents(run_id)}
    out: list[AgentSpec] = []
    for agent_id in dict.fromkeys(store.agents_with_unread(run_id)):
        a = agents.get(agent_id)
        if a is None or a.status != "active" or a.protected or a.role == "tester":
            continue
        if services.ledger.agent_remaining(a) <= 0:
            out.append(a)
    return out


def max_add_usd(services: Services, run_id: str) -> float:
    return max(0.0, MAX_RUN_BUDGET_USD - services.store.get_run(run_id).company_budget_usd)


def pause_payload(services: Services, run_id: str, reason: str,
                  agent_ids: list[str]) -> dict[str, Any]:
    """The human.interrupt payload (and the interrupt value) of a budget pause."""
    store = services.store
    run = store.get_run(run_id)
    started = store.events.query(run_id, types=[EventType.RUN_STARTED], limit=1)
    first_cap = float(started[0].payload.get("budget_usd") or run.company_budget_usd) \
        if started else run.company_budget_usd
    limit = max_add_usd(services, run_id)
    suggested = min(max(MIN_SUGGESTED_USD, round(first_cap * 0.5, 2)), limit)
    spent_by = store.spend_by_agent(run_id)
    agents = []
    for agent_id in agent_ids:
        a = store.get_agent(agent_id)
        agents.append({"id": a.id, "name": a.name, "role": a.role,
                       "spent_usd": spent_by.get(a.id, 0.0), "budget_usd": a.budget_usd})
    return {
        "kind": "budget_topup", "reason": reason, "message": REASON_TEXT[reason],
        "spent_usd": services.ledger.company_spent(run_id),
        "cap_usd": run.company_budget_usd, "agents": agents,
        "suggested_usd": round(suggested, 2), "max_add_usd": round(limit, 2),
    }


def top_up(services: Services, run_id: str, add_usd: float, agent_ids: list[str], *,
           actor_id: str = OWNER) -> dict[str, float]:
    """Raise the company cap by add_usd and share it out (see the module docstring).
    Returns agent id -> dollars added. Raises ValueError for a bad amount."""
    if not (isinstance(add_usd, (int, float)) and math.isfinite(add_usd) and add_usd > 0):
        raise ValueError("the amount must be a positive number of dollars")
    if add_usd > max_add_usd(services, run_id) + 1e-9:
        raise ValueError(f"a run's budget can be at most ${MAX_RUN_BUDGET_USD:.0f}")
    store = services.store
    store.raise_company_budget(run_id, float(add_usd), actor_id=actor_id,
                               reason="owner top-up")
    everyone = [a for a in store.list_agents(run_id) if a.status != "retired"]
    wanted = set(agent_ids)
    targets = [a for a in everyone if a.id in wanted] or everyone
    shares = _split(float(add_usd), targets)
    for a, share in zip(targets, shares, strict=True):
        if share <= 0:
            continue
        current = store.get_agent(a.id).budget_usd
        store.set_agent_budget(a.id, current + share, actor_id=actor_id,
                               reason=f"owner top-up: +${share:.4f}")
    ids = [a.id for a in everyone]
    for part in (services.ledger, services.gate):
        forget = getattr(part, "forget", None)
        if callable(forget):
            forget(run_id, ids)
    return {a.id: share for a, share in zip(targets, shares, strict=True)}


def _split(amount: float, targets: list[AgentSpec]) -> list[float]:
    """amount in proportion to each target's budget (equal shares when all are zero); the
    last share takes the rounding remainder so the parts add up exactly."""
    if not targets:
        return []
    weights = [max(a.budget_usd, 0.0) for a in targets]
    total = sum(weights)
    if total <= 0:
        weights, total = [1.0] * len(targets), float(len(targets))
    shares = [round(amount * w / total, 6) for w in weights[:-1]]
    shares.append(amount - sum(shares))
    return shares
