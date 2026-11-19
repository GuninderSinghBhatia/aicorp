"""V6 S2: cost forecast before approval. The math first (pure functions), then the
forecast_org hook on a real store with the fake LLM, then `aicorp forecast`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aicorp.config import FAKE_MODEL, ModelPrice, Settings
from aicorp.economics.forecast import (
    DEFAULT_CALLS,
    DEFAULT_TOKENS,
    MARGIN,
    Forecast,
    History,
    RoleHistory,
    SeatPlan,
    compute_forecast,
    forecast_org,
    percentile,
)
from aicorp.models.budget import LedgerEntry
from aicorp.models.events import EventType
from aicorp.models.org import OrgProposal, RoleProposal
from aicorp.models.run import Run

PRICE = ModelPrice(input_per_mtok=1.0, output_per_mtok=2.0)  # 1000/500 tokens = $0.002
CALL = 0.002


def _seat(name: str, role: str, **kw: object) -> SeatPlan:
    return SeatPlan(name=name, role=role, model=FAKE_MODEL, price=PRICE, **kw)  # type: ignore[arg-type]


def _hist(**roles: list[int]) -> History:
    return History(runs=5, by_role={
        r: RoleHistory(calls_per_seat=c, tokens_in=1000, tokens_out=500) for r, c in roles.items()})


# ---- math ---------------------------------------------------------------------------


def test_percentile_nearest_rank() -> None:
    assert percentile([5], 0.1) == 5
    assert percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 0.1) == 1
    assert percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 0.9) == 9
    assert percentile([3, 1, 2], 0.5) == 2  # unsorted input


def test_defaults_without_history_price_each_seat_by_its_model() -> None:
    seats = [_seat("ceo", "ceo"), _seat("builder", "builder"), _seat("tester", "tester"),
             _seat("hr", "hr")]
    fc = compute_forecast(seats, History(), cap_usd=1.0, run_tokens=(1000, 500))
    exp_calls = {s.role: DEFAULT_CALLS[s.role if s.role in DEFAULT_CALLS else "worker"][0]
                 for s in seats}
    assert [s.expected_calls for s in fc.seats] == [exp_calls[s.role] for s in seats]
    assert fc.expected_usd == pytest.approx(sum(exp_calls.values()) * CALL)
    assert fc.low_usd < fc.expected_usd < fc.high_usd <= fc.cap_usd
    assert "no history" in fc.basis


def test_default_tokens_when_the_run_has_no_calls_yet() -> None:
    fc = compute_forecast([_seat("b", "builder")], History(), cap_usd=10.0, run_tokens=None)
    tin, tout = DEFAULT_TOKENS
    per_call = (tin * 1.0 + tout * 2.0) / 1e6
    assert fc.expected_usd == pytest.approx(DEFAULT_CALLS["worker"][0] * per_call)


def test_history_sets_expected_calls_and_band_from_its_spread() -> None:
    hist = _hist(builder=[4, 5, 5, 5, 6], ceo=[5, 5, 5, 5, 5])
    fc = compute_forecast([_seat("ceo", "ceo"), _seat("builder", "builder")], hist,
                          cap_usd=1.0, run_tokens=None)
    assert fc.seats[1].expected_calls == pytest.approx(5.0)
    assert fc.expected_usd == pytest.approx(10 * CALL)
    # low = p10 * (1 - MARGIN), high = p90 * (1 + MARGIN), per seat
    assert fc.low_usd == pytest.approx((5 + 4) * (1 - MARGIN) * CALL)
    assert fc.high_usd == pytest.approx((5 + 6) * (1 + MARGIN) * CALL)
    assert fc.basis.startswith("history: 5 past runs")


def test_calls_already_made_are_counted_once_at_their_real_cost() -> None:
    """The CEO's planning call happened before the forecast: it is in the forecast at its
    ledger cost, and only the remaining calls are projected."""
    hist = _hist(ceo=[5, 5, 5])
    ceo = _seat("ceo", "ceo", done_calls=1, done_usd=0.01)
    fc = compute_forecast([ceo], hist, cap_usd=1.0, run_tokens=None)
    assert fc.seats[0].expected_usd == pytest.approx(0.01 + 4 * CALL)
    assert fc.expected_usd == pytest.approx(0.01 + 4 * CALL)
    # never below what is already spent
    done = _seat("ceo", "ceo", done_calls=9, done_usd=0.05)
    fc2 = compute_forecast([done], hist, cap_usd=1.0, run_tokens=None)
    assert fc2.low_usd == pytest.approx(0.05) and fc2.expected_usd == pytest.approx(0.05)


def test_unseen_worker_role_uses_pooled_worker_history_with_a_wide_band() -> None:
    hist = _hist(builder=[5, 5, 5, 5])
    fc = compute_forecast([_seat("w", "script_writer")], hist, cap_usd=1.0, run_tokens=None)
    assert fc.seats[0].expected_calls == pytest.approx(5)
    assert fc.low_usd == pytest.approx(5 * 0.5 * CALL)
    assert fc.high_usd == pytest.approx(5 * 2.0 * CALL)


def test_thin_role_history_uses_its_mean_with_a_wide_band() -> None:
    hist = _hist(script_writer=[3])
    fc = compute_forecast([_seat("w", "script_writer")], hist, cap_usd=1.0, run_tokens=None)
    assert fc.seats[0].expected_calls == pytest.approx(3)
    assert fc.low_usd == pytest.approx(1.5 * CALL) and fc.high_usd == pytest.approx(6 * CALL)


def test_a_seat_that_can_hire_widens_only_the_high_end() -> None:
    hist = _hist(builder=[5, 5, 5])
    plain = compute_forecast([_seat("b", "builder")], hist, cap_usd=1.0, run_tokens=None)
    hiring = compute_forecast([_seat("b", "builder", max_children=2)], hist, cap_usd=1.0,
                              run_tokens=None)
    assert hiring.expected_usd == pytest.approx(plain.expected_usd)
    assert hiring.low_usd == pytest.approx(plain.low_usd)
    assert hiring.high_usd > plain.high_usd


def test_high_never_exceeds_the_cap_and_the_basis_says_so() -> None:
    seats = [_seat("b", "builder")]
    fc = compute_forecast(seats, History(), cap_usd=0.005, run_tokens=(1000, 500))
    assert fc.high_usd == pytest.approx(0.005) and fc.expected_usd <= 0.005
    assert fc.low_usd <= fc.expected_usd <= fc.high_usd
    assert "cap" in fc.basis


def test_spend_outside_the_seats_is_included() -> None:
    fc = compute_forecast([_seat("b", "builder")], _hist(builder=[5, 5, 5]), cap_usd=1.0,
                          run_tokens=None, spent_usd=0.004)
    assert fc.expected_usd == pytest.approx(0.004 + 5 * CALL)


def test_compute_is_deterministic() -> None:
    args = ([_seat("ceo", "ceo"), _seat("b", "builder")], _hist(builder=[3, 9, 4, 6]))
    a = compute_forecast(*args, cap_usd=1.0, run_tokens=(800, 300))
    b = compute_forecast(*args, cap_usd=1.0, run_tokens=(800, 300))
    assert a == b


# ---- forecast_org on a real store -------------------------------------------------------


def _start(settings: Settings) -> tuple[object, str]:
    from aicorp.demo import build_demo_llm
    from aicorp.runtime.company import Company
    from aicorp.services import build_services

    services = build_services(settings, llm=build_demo_llm())
    company = Company(services)
    report = company.start("Build a CLI todo app in Python with add, list, done")
    assert report.awaiting_approval
    return services, report.run_id


def test_graph_emits_org_forecast_before_approval_without_an_llm_call(
    settings: Settings,
) -> None:
    services, run_id = _start(settings)
    store = services.store  # type: ignore[attr-defined]
    events = store.events.query(run_id)
    fc_events = [e for e in events if e.type == EventType.ORG_FORECAST]
    assert len(fc_events) == 1
    proposed = next(e for e in events if e.type == EventType.ORG_PROPOSED)
    assert fc_events[0].seq > proposed.seq
    # no llm.call between org.proposed and org.forecast
    assert not [e for e in events if e.type == EventType.LLM_CALL
                and proposed.seq < e.seq < fc_events[0].seq]
    fc = Forecast.model_validate(fc_events[0].payload)
    roles = [s.role for s in fc.seats]
    proposal = OrgProposal.model_validate(proposed.payload)
    assert roles == ["ceo", *[r.role for r in proposal.roles], "tester", "hr"]
    assert fc.cap_usd == store.get_run(run_id).company_budget_usd
    assert 0 < fc.low_usd <= fc.expected_usd <= fc.high_usd <= fc.cap_usd
    spent = services.ledger.company_spent(run_id)  # type: ignore[attr-defined]
    assert fc.low_usd >= spent > 0  # the planning call is in the forecast


def test_forecast_org_uses_finished_runs_as_history(settings: Settings) -> None:
    from aicorp.runtime.fake_llm import FakeLLM
    from aicorp.services import build_services

    services = build_services(settings, llm=FakeLLM())
    store = services.store
    for i in range(3):  # three finished runs where the builder made 7 calls
        _fake_finished_run(services, calls={"ceo": 4, "builder": 7, "tester": 2, "hr": 1})
    run = store.create_run(Run(goal="g", company_budget_usd=1.0))
    from aicorp.roles.ceo import ceo_agent_spec

    store.add_agent(ceo_agent_spec(run.id, settings), actor_id="system")
    proposal = OrgProposal(spec="s", acceptance_criteria=["a"], roles=[
        RoleProposal(name="builder", role="builder", system_prompt="p", tools=["write_file"],
                     budget_usd=0.2)])
    fc = forecast_org(services, run, proposal)
    assert fc is not None
    assert fc.basis.startswith("history: 3 past runs")
    by_role = {s.role: s.expected_calls for s in fc.seats}
    assert by_role == {"ceo": 4, "builder": 7, "tester": 2, "hr": 1}
    assert fc.expected_usd == pytest.approx(14 * CALL)


def test_forecast_org_ignores_history_from_the_other_model_kind(settings: Settings) -> None:
    """Scripted fake runs say nothing about real-model runs (and vice versa)."""
    from aicorp.runtime.fake_llm import FakeLLM
    from aicorp.services import build_services

    services = build_services(settings, llm=FakeLLM())
    for _ in range(3):
        _fake_finished_run(services, calls={"ceo": 4, "builder": 7}, model="anthropic:x")
    run = services.store.create_run(Run(goal="g", company_budget_usd=1.0))
    from aicorp.roles.ceo import ceo_agent_spec

    services.store.add_agent(ceo_agent_spec(run.id, settings), actor_id="system")
    proposal = OrgProposal(spec="s", acceptance_criteria=["a"], roles=[
        RoleProposal(name="b", role="builder", system_prompt="p", tools=[], budget_usd=0.2)])
    fc = forecast_org(services, run, proposal)
    assert fc is not None and "no history" in fc.basis


def test_only_approved_runs_that_ended_on_their_own_calibrate() -> None:
    from aicorp.economics.forecast import _calibrates

    approved = OrgProposal(roles=[], spec="s", acceptance_criteria=[])
    ok = Run(goal="g", company_budget_usd=1.0, approved_proposal=approved)
    assert _calibrates(ok.model_copy(update={"status": "finished"}))
    assert _calibrates(ok.model_copy(update={"status": "failed"}))  # e.g. tests or the cap
    assert not _calibrates(ok.model_copy(update={"status": "halted", "killed": True}))
    assert not _calibrates(ok.model_copy(update={"status": "running"}))
    assert not _calibrates(Run(goal="g", company_budget_usd=1.0, status="failed"))  # rejected


def test_forecast_org_never_raises(settings: Settings) -> None:
    class Broken:
        settings = None

    assert forecast_org(Broken(), Run(goal="g", company_budget_usd=1.0),  # type: ignore[arg-type]
                        OrgProposal(roles=[], spec="s", acceptance_criteria=[])) is None


def _fake_finished_run(services: object, *, calls: dict[str, int],
                       model: str = FAKE_MODEL) -> str:
    from aicorp.models.org import AgentSpec

    store = services.store  # type: ignore[attr-defined]
    run = store.create_run(Run(goal="g", company_budget_usd=1.0, approved_proposal=OrgProposal(
        roles=[], spec="s", acceptance_criteria=[])))
    for role, n in calls.items():
        agent = store.add_agent(AgentSpec(
            run_id=run.id, name=role, role=role, team="t", parent_id=None, reports_to="owner",
            system_prompt="p", tools=[], model=model, budget_usd=0.2, depth=0),
            actor_id="system")
        for _ in range(n):
            store.events.emit(run.id, EventType.LLM_CALL, agent.id,
                              payload={"model": model, "agent_name": role},
                              tokens_in=1000, tokens_out=500, cost_usd=CALL)
            store.add_ledger_entry(LedgerEntry(run_id=run.id, agent_id=agent.id, model=model,
                                               tokens_in=1000, tokens_out=500, usd=CALL))
    store.set_run_status(run.id, "finished", actor_id="system")
    return run.id


# ---- aicorp forecast --------------------------------------------------------------------


def test_cli_forecast_prints_the_forecast_and_json(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from aicorp import cli

    services, run_id = _start(settings)
    services.store.close()  # type: ignore[attr-defined]
    monkeypatch.setenv("AICORP_HOME", str(settings.home))
    assert cli.main(["forecast", run_id]) == 0
    out = capsys.readouterr().out
    assert "Cost forecast" in out and "builder" in out and "expected" in out
    assert cli.main(["forecast", run_id, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["forecast"]["low_usd"] <= data["forecast"]["high_usd"]
    assert data["run_id"] == run_id and "actual_usd" in data
    assert cli.main(["forecast", "nope"]) == 2


def test_format_forecast_lines() -> None:
    from aicorp.economics.forecast_cli import format_forecast

    fc = compute_forecast([_seat("builder", "builder")], History(), cap_usd=1.0,
                          run_tokens=(1000, 500))
    text = format_forecast(fc)
    assert "builder" in text and "$" in text and "cap" in text
    assert format_forecast(fc.model_dump()) == text
