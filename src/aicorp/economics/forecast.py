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

V6 S2 method (builder's call, docs/decisions.md "V6 S2"):
- Seats priced: the CEO, every proposed seat, the tester and HR (the runtime always adds
  the last two). Each seat's model comes from the run's role -> model mapping; its price
  from the price table.
- Calls per seat: from past runs in the store that were approved and ended on their own
  (finished or failed, not killed; eval task runs included),
  per role (preferring runs of the same template), using the same model kind (scripted
  fake vs real providers: one says nothing about the other). A sub-hire's calls count
  toward the seat that hired it. Expected = mean, band = [p10, p90] widened by MARGIN.
  Thin history (fewer than MIN_SAMPLES seats) or none: the role's own mean, else the
  pooled worker mean, else DEFAULT_CALLS, with a wide band (x0.5 .. x2).
- Tokens per call: the role's history mean, else this run's calls so far (the CEO's
  planning call), else DEFAULT_TOKENS.
- What the run already spent (the planning call) is counted at its ledger cost; only the
  remaining calls are projected. Everything is clipped to the company cap, which spend
  can never exceed; the basis says when the high end was clipped.
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from aicorp.config import FAKE_MODEL, ModelPrice

if TYPE_CHECKING:
    from aicorp.models.org import OrgProposal
    from aicorp.models.run import Run
    from aicorp.services import Services

_log = logging.getLogger(__name__)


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


# ---- tunables (builder's call) ----------------------------------------------------------

CORE_ROLES = ("ceo", "tester", "hr")
# role -> (expected, low, high) LLM calls per seat for a whole run, used with no history.
DEFAULT_CALLS: dict[str, tuple[float, float, float]] = {
    "ceo": (5, 3, 10),
    "tester": (3, 1, 8),
    "hr": (2, 1, 4),
    "worker": (6, 2, 15),  # any proposed seat
}
DEFAULT_TOKENS: tuple[float, float] = (3000.0, 600.0)  # (in, out) per call
MIN_SAMPLES = 3  # seats of a role needed before its spread sets the band
MARGIN = 0.25  # widens the history band: low = p10 * (1 - M), high = p90 * (1 + M)
THIN_LOW, THIN_HIGH = 0.5, 2.0  # band factors on the mean when history is thin or absent
MAX_HISTORY_RUNS = 50  # most recent finished runs read for calibration


# ---- pure math ----------------------------------------------------------------------------


class RoleHistory(BaseModel):
    calls_per_seat: list[float] = Field(default_factory=list)
    tokens_in: float = 0.0  # mean per call
    tokens_out: float = 0.0


class History(BaseModel):
    runs: int = 0
    eval_runs: int = 0  # how many of those runs were eval tasks
    by_role: dict[str, RoleHistory] = Field(default_factory=dict)
    workers: RoleHistory | None = None  # all non-core roles pooled


class SeatPlan(BaseModel):
    """One seat to price: its model's price and what it already spent in this run."""

    name: str
    role: str
    model: str
    price: ModelPrice
    done_calls: int = 0
    done_usd: float = 0.0
    max_children: int = 0  # can_hire seats may hire up to this many sub-agents


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile (deterministic, no interpolation)."""
    ordered = sorted(values)
    idx = max(math.ceil(q * len(ordered)) - 1, 0)
    return float(ordered[min(idx, len(ordered) - 1)])


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


def _pool(parts: list[RoleHistory]) -> RoleHistory:
    """Several roles' histories as one (tokens weighted by calls)."""
    calls = [c for h in parts for c in h.calls_per_seat]
    total = sum(calls)
    return RoleHistory(
        calls_per_seat=calls,
        tokens_in=sum(h.tokens_in * sum(h.calls_per_seat) for h in parts) / total if total else 0.0,
        tokens_out=sum(h.tokens_out * sum(h.calls_per_seat) for h in parts) / total
        if total else 0.0)


def _call_bands(role: str, history: History) -> tuple[float, float, float, RoleHistory | None]:
    """(expected, low, high) calls per seat for this role, plus the history used for its
    tokens per call (None = none)."""
    own = history.by_role.get(role)
    if own is not None and len(own.calls_per_seat) >= MIN_SAMPLES:
        calls = own.calls_per_seat
        return (_mean(calls), percentile(calls, 0.1) * (1 - MARGIN),
                percentile(calls, 0.9) * (1 + MARGIN), own)
    if own is not None and own.calls_per_seat:
        m = _mean(own.calls_per_seat)
        return m, m * THIN_LOW, m * THIN_HIGH, own
    pooled = None
    if role not in CORE_ROLES:
        pooled = history.workers or _pool(
            [h for r, h in history.by_role.items() if r not in CORE_ROLES])
    if pooled is not None and pooled.calls_per_seat:
        m = _mean(pooled.calls_per_seat)
        return m, m * THIN_LOW, m * THIN_HIGH, pooled
    exp, lo, hi = DEFAULT_CALLS[role if role in CORE_ROLES else "worker"]
    return exp, lo, hi, None


def compute_forecast(seats: list[SeatPlan], history: History, *, cap_usd: float,
                     run_tokens: tuple[float, float] | None, spent_usd: float = 0.0) -> Forecast:
    """Price the seats. `run_tokens`: mean (in, out) tokens of this run's calls so far, or
    None. `spent_usd`: the run's spend so far (counted even when no seat made it)."""
    out: list[SeatForecast] = []
    exp_total = low_total = high_total = 0.0
    worker_hi = _call_bands("worker", history)[2]
    for seat in seats:
        exp, lo, hi, hist = _call_bands(seat.role, history)
        if hist is not None and (hist.tokens_in or hist.tokens_out):
            tin, tout = hist.tokens_in, hist.tokens_out
        elif run_tokens is not None:
            tin, tout = run_tokens
        else:
            tin, tout = DEFAULT_TOKENS
        per_call = (tin * seat.price.input_per_mtok + tout * seat.price.output_per_mtok) / 1e6
        hires = seat.max_children * worker_hi  # sub-agents only raise the high end

        def cost(calls: float, extra: float = 0.0) -> float:
            return seat.done_usd + (max(calls - seat.done_calls, 0.0) + extra) * per_call  # noqa: B023

        seat_exp = cost(exp)
        exp_total += seat_exp
        low_total += cost(lo)
        high_total += cost(hi, hires)
        out.append(SeatForecast(name=seat.name, role=seat.role, model=seat.model,
                                expected_usd=round(seat_exp, 6),
                                expected_calls=round(max(exp, float(seat.done_calls)), 3)))
    outside = max(spent_usd - sum(s.done_usd for s in seats), 0.0)
    exp_total, low_total, high_total = (v + outside for v in (exp_total, low_total, high_total))

    if history.runs:
        basis = f"history: {history.runs} past runs"
        if history.eval_runs:
            basis += f" ({history.eval_runs} eval tasks)"
    else:
        basis = "price table and default call counts (no history)"
    if spent_usd > 0:
        basis += f"; ${spent_usd:.4f} already spent on planning"
    if high_total > cap_usd:
        basis += f"; high end clipped to the ${cap_usd:.2f} cap (spend can never exceed it)"
    high = min(high_total, cap_usd)
    expected = min(exp_total, high)
    low = min(low_total, expected)
    return Forecast(expected_usd=round(expected, 6), low_usd=round(low, 6),
                    high_usd=round(high, 6), cap_usd=cap_usd, basis=basis, seats=out)


# ---- store side -----------------------------------------------------------------------------


def _is_fake(model: str) -> bool:
    return model == FAKE_MODEL


def _seat_of(agent_id: str, agents: dict[str, object]) -> str:
    """The seat an agent's calls count toward: itself, or (for a sub-hire) the ancestor
    that sits at depth <= 1."""
    seen = 0
    current = agents.get(agent_id)
    while current is not None and getattr(current, "depth", 0) > 1 and seen < 10:
        parent = getattr(current, "parent_id", None)
        if parent is None or parent not in agents:
            break
        current = agents[parent]
        seen += 1
    return getattr(current, "id", agent_id)


def _run_role_samples(services: Services, run_id: str,
                      ) -> tuple[str | None, dict[str, list[tuple[int, int, int]]]]:
    """(ceo model, role -> [(calls, tokens_in, tokens_out) per seat]) of one run."""
    from aicorp.models.events import EventType

    store = services.store
    agents = {a.id: a for a in store.list_agents(run_id)}
    ceo_model = next((a.model for a in agents.values() if a.role == "ceo"), None)
    per_seat: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    for e in store.events.query(run_id, types=[EventType.LLM_CALL]):
        if "error" in e.payload or e.actor_id not in agents:
            continue  # a failed call has no usage; system calls belong to no seat
        acc = per_seat[_seat_of(e.actor_id, agents)]
        acc[0] += 1
        acc[1] += e.tokens_in
        acc[2] += e.tokens_out
    roles: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    for aid, agent in agents.items():
        if agent.depth > 1:
            continue  # folded into its seat
        calls, tin, tout = per_seat.get(aid, [0, 0, 0])
        roles[agent.role].append((calls, tin, tout))
    return ceo_model, roles


def _role_history(samples: list[tuple[int, int, int]]) -> RoleHistory:
    calls = sum(s[0] for s in samples)
    return RoleHistory(
        calls_per_seat=[float(s[0]) for s in samples],
        tokens_in=sum(s[1] for s in samples) / calls if calls else 0.0,
        tokens_out=sum(s[2] for s in samples) / calls if calls else 0.0,
    )


def _calibrates(run: Run) -> bool:
    """A past run whose whole cost is known and comparable: it was approved and ended on
    its own (finished, or failed e.g. on tests or the cap). Killed runs stopped early;
    rejected or still-open runs never did the work."""
    return (run.status in ("finished", "failed") and run.approved_proposal is not None
            and not run.killed)


def load_history(services: Services, *, fake: bool, template: str | None = None,
                 exclude_run: str | None = None) -> History:
    """Calibration data from the most recent finished runs whose models are of the same
    kind (fake or real). Per role: same-template runs when they have MIN_SAMPLES seats,
    else all runs."""
    store = services.store
    runs = [r for r in store.list_runs() if _calibrates(r) and r.id != exclude_run]
    runs = runs[-MAX_HISTORY_RUNS:]
    try:
        eval_run_ids = {r.run_id for r in store.list_eval_results() if r.run_id}
    except Exception:  # noqa: BLE001 - eval results are optional calibration data
        eval_run_ids = set()
    all_roles: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    tmpl_roles: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    used = evals = 0
    for run in runs:
        ceo_model, roles = _run_role_samples(services, run.id)
        if ceo_model is None or _is_fake(ceo_model) != fake:
            continue
        used += 1
        evals += run.id in eval_run_ids
        for role, samples in roles.items():
            all_roles[role].extend(samples)
            if template is not None and run.template == template:
                tmpl_roles[role].extend(samples)
    by_role: dict[str, RoleHistory] = {}
    for role, samples in all_roles.items():
        chosen = tmpl_roles.get(role, [])
        by_role[role] = _role_history(chosen if len(chosen) >= MIN_SAMPLES else samples)
    worker_samples = [s for role, ss in all_roles.items() if role not in CORE_ROLES
                      for s in ss]
    return History(runs=used, eval_runs=evals, by_role=by_role,
                   workers=_role_history(worker_samples) if worker_samples else None)


def forecast_org(services: Services, run: Run, proposal: OrgProposal) -> Forecast | None:
    """Forecast the run's cost for this proposal. None = no forecast (the graph then
    emits nothing). Must not raise (the graph also guards it)."""
    try:
        return _forecast_org(services, run, proposal)
    except Exception:  # noqa: BLE001 - a forecast must never block approval
        _log.warning("forecast failed for run %s", getattr(run, "id", "?"), exc_info=True)
        return None


def _forecast_org(services: Services, run: Run, proposal: OrgProposal) -> Forecast:
    from aicorp.models.events import EventType
    from aicorp.runtime.run_ops import run_settings

    settings = run_settings(services.settings, run)
    store = services.store
    agents = store.list_agents(run.id)
    ceo = next((a for a in agents if a.role == "ceo"), None)
    ceo_model = ceo.model if ceo is not None else settings.model_for_role("ceo")
    spent_by_agent = store.spend_by_agent(run.id)
    calls_by_agent: dict[str, int] = defaultdict(int)
    tin = tout = 0
    for e in store.events.query(run.id, types=[EventType.LLM_CALL]):
        if "error" in e.payload:
            continue
        calls_by_agent[e.actor_id] += 1
        tin += e.tokens_in
        tout += e.tokens_out
    n_calls = sum(calls_by_agent.values())
    run_tokens = (tin / n_calls, tout / n_calls) if n_calls and (tin or tout) else None

    def plan(name: str, role: str, model: str, agent_id: str | None = None,
             max_children: int = 0) -> SeatPlan:
        return SeatPlan(name=name, role=role, model=model, price=settings.price_for(model),
                        done_calls=calls_by_agent.get(agent_id, 0) if agent_id else 0,
                        done_usd=spent_by_agent.get(agent_id, 0.0) if agent_id else 0.0,
                        max_children=max_children)

    seats = [plan(ceo.name if ceo else "ceo", "ceo", ceo_model, ceo.id if ceo else None)]
    for r in proposal.roles:
        seats.append(plan(r.name, r.role, settings.model_for_role(r.role),
                          max_children=r.max_children if r.can_hire else 0))
    seats.append(plan("tester", "tester", settings.model_for_role("tester")))
    seats.append(plan("hr", "hr", settings.model_for_role("hr")))
    history = load_history(services, fake=_is_fake(ceo_model), template=run.template,
                           exclude_run=run.id)
    return compute_forecast(seats, history, cap_usd=run.company_budget_usd,
                            run_tokens=run_tokens, spent_usd=services.ledger.company_spent(run.id))
