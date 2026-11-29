"""S2 Governance: ledger, kill switch and gate (Part C 2.8). Tested on InMemoryStore."""

from __future__ import annotations

import pytest

from aicorp.config import DEFAULT_PRICE, FAKE_MODEL, ModelPrice, Settings
from aicorp.errors import Halted, TurnAborted
from aicorp.governance.gate import GovernanceGate
from aicorp.governance.killswitch import DbKillSwitch
from aicorp.governance.ledger import BudgetLedger
from aicorp.models.budget import Usage
from aicorp.models.events import EventType
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run
from tests.fakes import InMemoryStore

# One fake call: 1000 in * $1/M + 500 out * $2/M = $0.002
CALL = Usage(tokens_in=1000, tokens_out=500)
CALL_USD = 0.002


def _spec(run_id: str, name: str, *, budget: float = 0.5, reports_to: str = "owner") -> AgentSpec:
    return AgentSpec(run_id=run_id, name=name, role=name, team="eng", parent_id=None,
                     reports_to=reports_to, system_prompt="x", tools=["send_memo"],
                     model=FAKE_MODEL, budget_usd=budget, depth=1)


class World:
    def __init__(self, settings: Settings, cap: float = 1.0) -> None:
        self.settings = settings
        self.store = InMemoryStore()
        self.run = self.store.create_run(Run(goal="g", company_budget_usd=cap))
        self.ledger = BudgetLedger(self.store, settings)
        self.ks = DbKillSwitch(self.store)
        self.gate = GovernanceGate(self.store, self.ledger, self.ks)

    def hire(self, name: str, **kw: object) -> AgentSpec:
        return self.store.add_agent(_spec(self.run.id, name, **kw), actor_id="system")  # type: ignore[arg-type]

    def events(self, t: EventType) -> list:
        return self.store.events.query(self.run.id, types=[t])

    def spend(self, agent: AgentSpec, usd: float) -> None:
        """Charge exactly `usd` on the fake model ($2/M output tokens)."""
        self.ledger.charge(self.run.id, agent.id, FAKE_MODEL,
                           Usage(tokens_in=0, tokens_out=round(usd * 1e6 / 2)))


@pytest.fixture
def w(settings: Settings) -> World:
    return World(settings)


# ---- ledger: price math -----------------------------------------------------------

def test_cost_of_uses_price_per_million_tokens(w: World) -> None:
    assert w.ledger.cost_of(FAKE_MODEL, CALL) == pytest.approx(CALL_USD)
    # Claude Opus 5.5 list price: $4 in + $20 out per million tokens.
    assert w.ledger.cost_of("anthropic:claude-opus-5-5",
                            Usage(tokens_in=1_000_000, tokens_out=1_000_000)) == pytest.approx(24.0)
    assert w.ledger.cost_of(FAKE_MODEL, Usage()) == 0.0


def test_cost_of_unknown_model_uses_expensive_default(w: World) -> None:
    u = Usage(tokens_in=2_000_000, tokens_out=1_000_000)
    expected = 2 * DEFAULT_PRICE.input_per_mtok + DEFAULT_PRICE.output_per_mtok
    assert w.ledger.cost_of("nobody:unknown", u) == pytest.approx(expected)


def test_cost_of_reads_settings_overrides(settings: Settings) -> None:
    settings.prices["x:cheap"] = ModelPrice(input_per_mtok=0.5, output_per_mtok=0.25)
    w = World(settings)
    assert w.ledger.cost_of("x:cheap", Usage(tokens_in=4_000_000, tokens_out=4_000_000)) == pytest.approx(3.0)


def test_charge_writes_ledger_row_and_budget_charged_event(w: World) -> None:
    a = w.hire("builder")
    entry = w.ledger.charge(w.run.id, a.id, FAKE_MODEL, CALL)
    assert entry.usd == pytest.approx(CALL_USD)
    assert (entry.tokens_in, entry.tokens_out, entry.model) == (1000, 500, FAKE_MODEL)
    charged = w.events(EventType.BUDGET_CHARGED)
    assert len(charged) == 1
    assert charged[0].actor_id == a.id and charged[0].cost_usd == pytest.approx(CALL_USD)


def test_spent_and_remaining(w: World) -> None:
    a, b = w.hire("builder", budget=0.3), w.hire("fixer", budget=0.3)
    w.spend(a, 0.1)
    w.spend(a, 0.05)
    w.spend(b, 0.2)
    assert w.ledger.agent_remaining(a) == pytest.approx(0.15)
    assert w.ledger.agent_remaining(b) == pytest.approx(0.1)
    assert w.ledger.company_spent(w.run.id) == pytest.approx(0.35)
    assert w.ledger.company_remaining(w.run.id) == pytest.approx(0.65)


# ---- ledger: budget.warning -------------------------------------------------------

def test_warning_emitted_exactly_once_when_crossing_fraction(w: World) -> None:
    a = w.hire("builder", budget=5.0)
    w.spend(a, 0.5)
    w.spend(a, 0.29)  # 0.79 of 1.00: below 0.8
    assert w.events(EventType.BUDGET_WARNING) == []
    w.spend(a, 0.02)  # 0.81: crosses
    w.spend(a, 0.05)
    w.spend(a, 0.5)   # past the cap: still no second warning
    warnings = w.events(EventType.BUDGET_WARNING)
    assert len(warnings) == 1
    p = warnings[0].payload
    assert p["spent"] == pytest.approx(0.81)
    assert p["cap"] == pytest.approx(1.0)
    assert p["fraction"] == pytest.approx(0.8)


def test_warning_once_per_run_even_across_ledger_instances(w: World) -> None:
    a = w.hire("builder", budget=5.0)
    w.spend(a, 0.85)
    other = BudgetLedger(w.store, w.settings)  # e.g. a resumed process
    other.charge(w.run.id, a.id, FAKE_MODEL, CALL)
    assert len(w.events(EventType.BUDGET_WARNING)) == 1


def test_warning_is_per_run(settings: Settings) -> None:
    w = World(settings)
    run2 = w.store.create_run(Run(goal="g2", company_budget_usd=1.0))
    a = w.hire("builder", budget=5.0)
    b = w.store.add_agent(_spec(run2.id, "builder", budget=5.0), actor_id="system")
    w.spend(a, 0.9)
    w.ledger.charge(run2.id, b.id, FAKE_MODEL, Usage(tokens_out=450_000))
    assert len(w.store.events.query(w.run.id, types=[EventType.BUDGET_WARNING])) == 1
    assert len(w.store.events.query(run2.id, types=[EventType.BUDGET_WARNING])) == 1


# ---- kill switch ------------------------------------------------------------------

def test_killswitch_engage_sets_db_flag_and_emits_once(w: World) -> None:
    assert not w.ks.is_engaged(w.run.id)
    w.ks.engage(w.run.id, reason="stop")
    w.ks.engage(w.run.id, reason="again")
    assert w.ks.is_engaged(w.run.id)
    assert w.store.is_killed(w.run.id)
    ev = w.events(EventType.KILLSWITCH_ENGAGED)
    assert len(ev) == 1 and ev[0].actor_id == "owner" and ev[0].payload["reason"] == "stop"


def test_kill_through_second_instance_is_seen(w: World) -> None:
    other = DbKillSwitch(w.store)  # e.g. `aicorp kill` in another process
    other.engage(w.run.id, actor_id="owner", reason="cli")
    assert w.ks.is_engaged(w.run.id)
    a = w.hire("builder")
    with pytest.raises(Halted) as ei:
        w.gate.check(a)
    assert ei.value.reason == "killswitch"


def test_kill_made_directly_in_store_is_seen(w: World) -> None:
    w.store.set_killed(w.run.id, actor_id="owner", reason="db")
    assert w.ks.is_engaged(w.run.id)


# ---- gate -------------------------------------------------------------------------

def test_gate_passes_healthy_agent(w: World) -> None:
    a = w.hire("builder")
    assert w.gate.check(a) is None
    assert w.events(EventType.BUDGET_EXCEEDED) == []


def test_kill_wins_over_everything(w: World) -> None:
    ceo = w.hire("ceo", budget=1.0)
    a = w.hire("builder", budget=0.1, reports_to=ceo.id)
    w.spend(a, 1.2)  # agent AND company over budget
    w.store.set_agent_status(a.id, "retired", actor_id="system")
    w.ks.engage(w.run.id)
    with pytest.raises(Halted) as ei:
        w.gate.check(a)
    assert ei.value.reason == "killswitch"
    assert w.events(EventType.BUDGET_EXCEEDED) == []
    assert w.store.list_memos(w.run.id) == []


def test_killed_and_over_budget_halts_with_killswitch(w: World) -> None:
    a = w.hire("builder", budget=0.1)
    w.spend(a, 0.2)
    w.ks.engage(w.run.id)
    with pytest.raises(Halted) as ei:
        w.gate.check(a)
    assert ei.value.reason == "killswitch"


def test_retired_agent_aborted_using_fresh_store_read(w: World) -> None:
    a = w.hire("builder")
    w.store.set_agent_status(a.id, "retired", actor_id="system")
    with pytest.raises(TurnAborted) as ei:
        w.gate.check(a)  # stale spec still says "active"
    assert ei.value.reason == "agent_retired"


def test_retired_checked_before_agent_budget(w: World) -> None:
    a = w.hire("builder", budget=0.1)
    w.spend(a, 0.2)
    w.store.set_agent_status(a.id, "retired", actor_id="system")
    with pytest.raises(TurnAborted) as ei:
        w.gate.check(a)
    assert ei.value.reason == "agent_retired"
    assert w.events(EventType.BUDGET_EXCEEDED) == []


def test_agent_budget_exceeded_escalates_once(w: World) -> None:
    ceo = w.hire("ceo", budget=1.0)
    a = w.hire("builder", budget=0.1, reports_to=ceo.id)
    w.spend(a, 0.1)  # remaining == 0 counts as exhausted
    for _ in range(3):
        with pytest.raises(TurnAborted) as ei:
            w.gate.check(a)
        assert ei.value.reason == "agent_budget_exceeded"
    exceeded = w.events(EventType.BUDGET_EXCEEDED)
    assert len(exceeded) == 1
    assert exceeded[0].payload["scope"] == "agent"
    assert exceeded[0].target_id == a.id
    memos = w.store.list_memos(w.run.id)
    assert len(memos) == 1
    m = memos[0]
    assert (m.kind, m.from_id, m.to_id) == ("status", "system", ceo.id)
    assert len(w.events(EventType.MEMO_SENT)) == 1


def test_agent_budget_escalation_skipped_when_reporting_to_owner(w: World) -> None:
    ceo = w.hire("ceo", budget=0.1, reports_to="owner")
    w.spend(ceo, 0.2)
    with pytest.raises(TurnAborted):
        w.gate.check(ceo)
    assert len(w.events(EventType.BUDGET_EXCEEDED)) == 1
    assert w.store.list_memos(w.run.id) == []


def test_agent_budget_exceeded_once_per_agent_not_per_run(w: World) -> None:
    ceo = w.hire("ceo", budget=1.0)
    a = w.hire("builder", budget=0.1, reports_to=ceo.id)
    b = w.hire("fixer", budget=0.1, reports_to=ceo.id)
    w.spend(a, 0.1)
    w.spend(b, 0.1)
    for spec in (a, b, a, b):
        with pytest.raises(TurnAborted):
            w.gate.check(spec)
    assert [e.target_id for e in w.events(EventType.BUDGET_EXCEEDED)] == [a.id, b.id]
    assert len(w.store.list_memos(w.run.id)) == 2


def test_agent_budget_exceeded_once_across_gate_instances(w: World) -> None:
    ceo = w.hire("ceo", budget=1.0)
    a = w.hire("builder", budget=0.1, reports_to=ceo.id)
    w.spend(a, 0.1)
    with pytest.raises(TurnAborted):
        w.gate.check(a)
    other = GovernanceGate(w.store, w.ledger, w.ks)
    with pytest.raises(TurnAborted):
        other.check(a)
    assert len(w.events(EventType.BUDGET_EXCEEDED)) == 1
    assert len(w.store.list_memos(w.run.id)) == 1


def test_company_cap_halts_even_when_agent_has_budget(w: World) -> None:
    a = w.hire("builder", budget=5.0)
    w.spend(a, 1.0)  # spent == cap
    assert w.ledger.agent_remaining(a) > 0
    for _ in range(2):
        with pytest.raises(Halted) as ei:
            w.gate.check(a)
        assert ei.value.reason == "company_budget_exceeded"
    exceeded = w.events(EventType.BUDGET_EXCEEDED)
    assert len(exceeded) == 1
    p = exceeded[0].payload
    assert p["scope"] == "company"
    assert p["spent"] == pytest.approx(1.0) and p["cap"] == pytest.approx(1.0)


def test_agent_budget_checked_before_company_cap(w: World) -> None:
    a = w.hire("builder", budget=0.1)
    w.spend(a, 1.5)
    with pytest.raises(TurnAborted) as ei:
        w.gate.check(a)
    assert ei.value.reason == "agent_budget_exceeded"


def test_company_cap_reads_run_not_settings(settings: Settings) -> None:
    w = World(settings, cap=0.05)  # settings.limits says 1.0
    a = w.hire("builder", budget=5.0)
    w.spend(a, 0.05)
    with pytest.raises(Halted):
        w.gate.check(a)
