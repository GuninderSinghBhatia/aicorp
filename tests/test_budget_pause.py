"""Budget pause (2026-12-03): a run that runs out of money waits for the owner to add
money or stop, instead of failing (settings.budget_pause). governance/topup.py,
runtime/graph.py budget_gate, runtime/dispatcher.py."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from aicorp.config import FAKE_MODEL, Settings
from aicorp.errors import Halted, TurnAborted
from aicorp.governance import topup
from aicorp.governance.gate import GovernanceGate
from aicorp.governance.killswitch import DbKillSwitch
from aicorp.governance.ledger import BudgetLedger
from aicorp.models.budget import LedgerEntry
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run
from aicorp.runtime.dispatcher import dispatch
from tests.fakes import InMemoryStore
from tests.test_api import api  # noqa: F401 - fixture
from tests.test_runtime import (  # noqa: F401 - `h` is a fixture
    Harness,
    _happy_scripts,
    _proposal,
    fake_team_agent_specs,
    h,
)


@pytest.fixture
def hp(h: Harness) -> Harness:
    """The runtime harness with budget pauses on (as the CLI and server run)."""
    h.services.settings.budget_pause = True
    _happy_scripts(h)
    return h


def _start_low(h: Harness) -> tuple[Any, str]:
    """Plan and propose on the normal budget, then leave only $0.001 for the team, so the
    first building call runs into the company cap."""
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    h.store._update_run(run_id, company_budget_usd=h.store.run_spent(run_id) + 0.001)
    return company, run_id


def _pending(h: Harness, run_id: str) -> dict[str, Any]:
    asks = h.events(run_id, EventType.HUMAN_INTERRUPT)
    return asks[-1].payload


# ---- the graph: pause, top up, stop --------------------------------------------------------


def test_company_cap_pauses_instead_of_failing(hp: Harness) -> None:
    company, run_id = _start_low(hp)
    rep = company.approve(run_id)
    assert rep.status == "running"  # not failed
    assert rep.pending is not None and rep.pending["kind"] == "budget_topup"
    assert rep.pending["reason"] == "company_cap"
    ask = _pending(hp, run_id)
    assert ask["kind"] == "budget_topup"
    assert ask["spent_usd"] >= ask["cap_usd"] - 0.001 - 1e-9
    assert 0 < ask["suggested_usd"] <= ask["max_add_usd"]
    assert not hp.events(run_id, EventType.RUN_FAILED)


def test_top_up_resumes_and_finishes(hp: Harness) -> None:
    company, run_id = _start_low(hp)
    company.approve(run_id)
    cap = hp.store.get_run(run_id).company_budget_usd
    rep = company.respond(run_id, {"add_usd": 1.0})
    # The tester's budget was sized from the low cap at approval, so it runs out next: a
    # second pause, for the tester only, and its top-up goes to the tester.
    assert rep.pending is not None and rep.pending["reason"] == "tester_out_of_budget"
    tester = next(a for a in hp.store.list_agents(run_id) if a.role == "tester")
    assert [a["id"] for a in rep.pending["agents"]] == [tester.id]
    before = hp.store.get_agent(tester.id).budget_usd
    rep = company.respond(run_id, {"add_usd": 0.5})
    assert hp.store.get_agent(tester.id).budget_usd == pytest.approx(before + 0.5)
    assert rep.status == "finished", rep.failure_reason
    assert rep.cap_usd == pytest.approx(cap + 1.5)
    topped = hp.events(run_id, EventType.BUDGET_TOPPED_UP)
    assert [(e.payload["old_cap"], e.payload["added"]) for e in topped] == [
        (pytest.approx(cap), 1.0), (pytest.approx(cap + 1.0), 0.5)]
    reply = [e for e in hp.events(run_id, EventType.HUMAN_REPLY)
             if e.payload.get("kind") == "budget_topup"]
    assert [e.payload["add_usd"] for e in reply] == [1.0, 0.5]
    assert not any(e.payload["stop"] for e in reply)
    # company cap reached: the money is shared over every working agent, in proportion
    allocs = [e for e in hp.events(run_id, EventType.BUDGET_ALLOCATED)
              if e.payload.get("reason", "").startswith("owner top-up")]
    assert sum(e.payload["new"] - e.payload["old"] for e in allocs) == pytest.approx(1.5)
    assert len({e.target_id for e in allocs}) > 2  # the first top-up went to everyone


def test_stop_ends_the_run_as_before(hp: Harness) -> None:
    company, run_id = _start_low(hp)
    company.approve(run_id)
    rep = company.respond(run_id, {"stop": True})
    assert rep.status == "failed" and rep.failure_reason == "company_budget_exceeded"
    assert not hp.events(run_id, EventType.BUDGET_TOPPED_UP)


def test_kill_while_paused_halts(hp: Harness) -> None:
    company, run_id = _start_low(hp)
    company.approve(run_id)
    hp.services.killswitch.engage(run_id, actor_id="owner", reason="stop")
    rep = company.respond(run_id, {"add_usd": 1.0})
    assert rep.status == "halted" and rep.failure_reason == "killswitch"
    assert not hp.events(run_id, EventType.BUDGET_TOPPED_UP)


def test_pause_off_keeps_the_old_failure(h: Harness) -> None:
    _happy_scripts(h)
    assert h.services.settings.budget_pause is False  # the dataclass default (unit tests)
    company, run_id = _start_low(h)
    rep = company.approve(run_id)
    assert rep.status == "failed" and rep.failure_reason == "company_budget_exceeded"
    assert rep.pending is None


def test_settings_from_env_turns_the_pause_on(monkeypatch: pytest.MonkeyPatch,
                                              tmp_path: Any) -> None:
    monkeypatch.setenv("AICORP_HOME", str(tmp_path))
    monkeypatch.delenv("AICORP_BUDGET_PAUSE", raising=False)
    assert Settings.from_env().budget_pause is True
    monkeypatch.setenv("AICORP_BUDGET_PAUSE", "0")
    assert Settings.from_env().budget_pause is False


# ---- the dispatcher: agents out of budget ---------------------------------------------------


def _with_builder(h: Harness) -> tuple[str, AgentSpec, AgentSpec]:
    from aicorp.models.org import OrgProposal

    run_id = h.company().start("Build a todo CLI").run_id
    ceo = h.store.get_agent_by_name(run_id, "ceo")
    assert ceo is not None
    builder = fake_team_agent_specs(run_id, OrgProposal(**_proposal("builder")), ceo,
                                    h.services.settings)[0]
    h.store.add_agent(builder, actor_id="system")
    return run_id, ceo, builder


def test_agents_out_of_budget_pause_with_their_ids(hp: Harness) -> None:
    run_id, _ceo, builder = _with_builder(hp)
    hp.store.send_memo(Memo(run_id=run_id, kind="task", from_id="owner", to_id=builder.id,
                            subject="s", body="b"))
    hp.store.add_ledger_entry(LedgerEntry(run_id=run_id, agent_id=builder.id, model=FAKE_MODEL,
                                          tokens_in=0, tokens_out=0, usd=builder.budget_usd))
    cmd = dispatch(hp.services, {"run_id": run_id, "superstep": 0, "idle_nudges": 0})
    assert cmd.goto == "budget_gate"
    assert cmd.update["budget_pause"] == {"reason": "agents_out_of_budget",
                                          "resume": "dispatcher", "agent_ids": [builder.id]}


def test_agents_out_of_budget_without_pause_nudges_as_before(h: Harness) -> None:
    _happy_scripts(h)
    run_id, ceo, builder = _with_builder(h)
    h.store.send_memo(Memo(run_id=run_id, kind="task", from_id="owner", to_id=builder.id,
                           subject="s", body="b"))
    h.store.add_ledger_entry(LedgerEntry(run_id=run_id, agent_id=builder.id, model=FAKE_MODEL,
                                         tokens_in=0, tokens_out=0, usd=builder.budget_usd))
    cmd = dispatch(h.services, {"run_id": run_id, "superstep": 0, "idle_nudges": 0})
    assert cmd.goto != "budget_gate"
    assert cmd.update["pending_agent_ids"] == [ceo.id]  # the CEO is nudged


def test_top_up_goes_to_the_agents_that_ran_out(hp: Harness) -> None:
    run_id, ceo, builder = _with_builder(hp)
    cap = hp.store.get_run(run_id).company_budget_usd
    ceo_before = hp.store.get_agent(ceo.id).budget_usd
    shares = topup.top_up(hp.services, run_id, 0.5, [builder.id])
    assert shares == {builder.id: pytest.approx(0.5)}
    assert hp.store.get_agent(builder.id).budget_usd == pytest.approx(builder.budget_usd + 0.5)
    assert hp.store.get_agent(ceo.id).budget_usd == ceo_before
    assert hp.store.get_run(run_id).company_budget_usd == pytest.approx(cap + 0.5)


@pytest.mark.parametrize("amount", [0, -1, float("nan"), float("inf"), 5000])
def test_top_up_refuses_bad_amounts(hp: Harness, amount: float) -> None:
    run_id, _ceo, builder = _with_builder(hp)
    with pytest.raises(ValueError):
        topup.top_up(hp.services, run_id, amount, [builder.id])
    assert not hp.events(run_id, EventType.BUDGET_TOPPED_UP)


def test_split_is_proportional_and_exact() -> None:
    def agent(budget: float) -> AgentSpec:
        return AgentSpec(run_id="r", name=f"a{budget}", role="builder", team="t", parent_id=None,
                         reports_to="owner", system_prompt="x", tools=[], model=FAKE_MODEL,
                         budget_usd=budget, depth=1)

    shares = topup._split(1.0, [agent(0.1), agent(0.3)])
    assert shares == [pytest.approx(0.25), pytest.approx(0.75)] and sum(shares) == 1.0
    assert topup._split(0.9, [agent(0.0), agent(0.0), agent(0.0)]) == [
        pytest.approx(0.3)] * 3


# ---- the real ledger and gate: report again after a top-up ----------------------------------


def test_real_ledger_and_gate_report_again_after_a_top_up(settings: Settings) -> None:
    store = InMemoryStore()
    run = store.create_run(Run(goal="g", company_budget_usd=0.01))
    ledger = BudgetLedger(store, settings)
    gate = GovernanceGate(store, ledger, DbKillSwitch(store))
    agent = store.add_agent(AgentSpec(
        run_id=run.id, name="b", role="builder", team="eng", parent_id=None,
        reports_to="owner", system_prompt="x", tools=[], model=FAKE_MODEL, budget_usd=0.01,
        depth=1),
        actor_id="system")
    with pytest.raises(TurnAborted):
        ledger.reserve(run.id, agent.id, 0.02)  # more than the agent has: marked exhausted
    store.add_ledger_entry(LedgerEntry(run_id=run.id, agent_id=agent.id, model=FAKE_MODEL,
                                       tokens_in=0, tokens_out=0, usd=0.01))
    with pytest.raises(TurnAborted):
        gate.check(agent)
    assert len(store.events.query(run.id, types=[EventType.BUDGET_EXCEEDED])) == 1

    from aicorp.services import Services

    services = Services(settings=settings, store=store, ledger=ledger, gate=gate,  # type: ignore[arg-type]
                        killswitch=gate.killswitch, llm=None, tools=None,  # type: ignore[arg-type]
                        workspaces=None)  # type: ignore[arg-type]
    topup.top_up(services, run.id, 0.05, [agent.id])
    agent = store.get_agent(agent.id)
    gate.check(agent)  # works again: the in-memory "exhausted" mark is gone
    assert ledger.agent_remaining(agent) == pytest.approx(0.05)
    store.add_ledger_entry(LedgerEntry(run_id=run.id, agent_id=agent.id, model=FAKE_MODEL,
                                       tokens_in=0, tokens_out=0, usd=0.05))
    with pytest.raises((TurnAborted, Halted)):
        gate.check(agent)
    # runs out again after the top-up: reported again
    assert len(store.events.query(run.id, types=[EventType.BUDGET_EXCEEDED])) == 2


# ---- the API ----------------------------------------------------------------------------------


def test_budget_route_refuses_when_nothing_waits(api: tuple[TestClient, Any]) -> None:
    client, ctl = api
    r = client.post("/api/runs", json={"goal": "Build a todo CLI"})
    run_id = r.json()["run_id"]
    assert ctl.wait_idle(run_id, 60)
    r = client.post(f"/api/runs/{run_id}/budget", json={"add_usd": 1.0})
    assert r.status_code == 409 and "budget" in r.json()["detail"]
    assert client.post(f"/api/runs/{run_id}/budget", json={"add_usd": -1}).status_code == 422
    assert client.post(f"/api/runs/{run_id}/budget", json={"add_usd": 5000}).status_code == 422
    assert client.post("/api/runs/nope/budget", json={"stop": True}).status_code == 404
