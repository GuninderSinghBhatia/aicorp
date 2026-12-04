"""V1 fix F1: the company budget is a hard cap (reservation before every LLM call).

Regression tests for:
- H1: one call could overshoot without bound (no max_tokens, check-only gate).
- H2: parallel turns all passed the gate before any was charged.
- H3: missing usage metadata made calls free.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings as hsettings
from hypothesis import strategies as st
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from aicorp.config import FAKE_MODEL, Settings
from aicorp.errors import Halted, TurnAborted
from aicorp.governance.gate import GovernanceGate
from aicorp.governance.killswitch import DbKillSwitch
from aicorp.governance.ledger import BudgetLedger
from aicorp.models.budget import Usage
from aicorp.models.events import EventType
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.runtime.llm import LLMResponse, estimate_usage, governed_call
from aicorp.services import Services
from tests.fakes import FlatLedger, InMemoryStore

MSGS = [HumanMessage(content="x" * 300)]  # estimate: 100 input tokens


def _spec(run_id: str, name: str, budget: float, reports_to: str = "owner") -> AgentSpec:
    return AgentSpec(run_id=run_id, name=name, role="builder", team="eng", parent_id=None,
                     reports_to=reports_to, system_prompt="x", tools=[], model=FAKE_MODEL,
                     budget_usd=budget, depth=1)


class MaxUsageLLM:
    """Obeys max_tokens and always uses all of it (the worst case). Optional delay and
    barrier make parallel calls overlap."""

    def __init__(self, settings: Settings, *, delay_s: float = 0.0,
                 usage: Usage | None = None, fail: Exception | None = None) -> None:
        self.settings, self.delay_s, self.usage, self.fail = settings, delay_s, usage, fail
        self.calls = 0
        self._lock = threading.Lock()

    def call(self, agent: AgentSpec, messages: Sequence[BaseMessage],
             tools: Sequence[dict[str, Any]]) -> LLMResponse:
        with self._lock:
            self.calls += 1
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.fail is not None:
            raise self.fail
        usage = self.usage or estimate_usage(messages, tools, self.settings.max_tokens_per_call)
        return LLMResponse(message=AIMessage(content="ok"), usage=usage, model=agent.model)


class World:
    def __init__(self, settings: Settings, llm: Any, cap: float = 1.0) -> None:
        self.settings = settings
        self.store = InMemoryStore()
        self.run = self.store.create_run(Run(goal="g", company_budget_usd=cap))
        self.ledger = BudgetLedger(self.store, settings)
        self.gate = GovernanceGate(self.store, self.ledger, DbKillSwitch(self.store))
        self.llm = llm
        self.services = Services(settings=settings, store=self.store, ledger=self.ledger,  # type: ignore[arg-type]
                                 gate=self.gate, killswitch=self.gate.killswitch, llm=llm,
                                 tools=None, workspaces=None)  # type: ignore[arg-type]

    def hire(self, name: str, budget: float = 10.0, reports_to: str = "owner") -> AgentSpec:
        return self.store.add_agent(_spec(self.run.id, name, budget, reports_to), actor_id="system")

    def events(self, t: EventType) -> list[Any]:
        return self.store.events.query(self.run.id, types=[t])

    def worst(self) -> float:
        return self.ledger.cost_of(FAKE_MODEL, estimate_usage(MSGS, [], self.settings.max_tokens_per_call))


# ---- estimate -----------------------------------------------------------------------

def test_estimate_rounds_chars_over_three_up_and_counts_tools() -> None:
    assert estimate_usage([HumanMessage(content="abcd")], [], 50) == Usage(tokens_in=2, tokens_out=50)
    schema = {"type": "function", "function": {"name": "t", "description": "d", "parameters": {}}}
    with_tools = estimate_usage([HumanMessage(content="abcd")], [schema], 50)
    assert with_tools.tokens_in > 2


# ---- H1: a single call cannot exceed the cap ----------------------------------------

def test_single_call_that_cannot_fit_is_refused_before_calling(settings: Settings) -> None:
    w = World(settings, MaxUsageLLM(settings), cap=0.005)  # worst case ~ $0.0083
    a = w.hire("a")
    with pytest.raises(Halted) as ei:
        governed_call(w.services, a, MSGS, [])
    assert ei.value.reason == "company_budget_exceeded"
    assert w.llm.calls == 0
    assert w.ledger.company_spent(w.run.id) == 0
    exceeded = w.events(EventType.BUDGET_EXCEEDED)
    assert len(exceeded) == 1 and exceeded[0].payload["scope"] == "company"
    assert w.ledger.company_remaining(w.run.id) <= 0  # the dispatcher stops the run


def test_sequential_worst_case_calls_never_exceed_cap(settings: Settings) -> None:
    w = World(settings, MaxUsageLLM(settings), cap=0.05)
    a = w.hire("a")
    n = 0
    with pytest.raises(Halted):
        for _ in range(100):
            governed_call(w.services, a, MSGS, [])
            n += 1
    assert n == int(0.05 // w.worst())
    assert w.ledger.company_spent(w.run.id) <= 0.05 + 1e-12
    # once-only: a second refusal emits nothing new
    with pytest.raises(Halted):
        governed_call(w.services, a, MSGS, [])
    assert len(w.events(EventType.BUDGET_EXCEEDED)) == 1


# ---- H2: parallel turns cannot overspend --------------------------------------------

@pytest.mark.parametrize("ledger_cls", [BudgetLedger, FlatLedger])
def test_parallel_turns_never_push_spend_above_cap(settings: Settings, ledger_cls: Any) -> None:
    llm = MaxUsageLLM(settings, delay_s=0.02)
    w = World(settings, llm, cap=0.05)
    if ledger_cls is FlatLedger:
        w.ledger = FlatLedger(w.store, settings)  # type: ignore[assignment]
        w.gate = GovernanceGate(w.store, w.ledger, DbKillSwitch(w.store))
        w.services.ledger, w.services.gate = w.ledger, w.gate
    agents = [w.hire(f"a{i}") for i in range(16)]
    start = threading.Barrier(len(agents))
    outcomes: list[str] = []

    def turn(spec: AgentSpec) -> None:
        start.wait()
        for _ in range(5):
            try:
                governed_call(w.services, spec, MSGS, [])
            except (Halted, TurnAborted) as exc:
                outcomes.append(exc.reason)
                return
        outcomes.append("ok")

    threads = [threading.Thread(target=turn, args=(a,)) for a in agents]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert "company_budget_exceeded" in outcomes  # contention really happened
    assert w.ledger.company_spent(w.run.id) <= 0.05 + 1e-12
    assert llm.calls == len(w.store.ledger)  # every call that ran was charged


def test_agent_reservations_are_atomic_too(settings: Settings) -> None:
    llm = MaxUsageLLM(settings, delay_s=0.02)
    w = World(settings, llm, cap=10.0)
    a = w.hire("a", budget=0.02)  # fits two worst-case calls
    start = threading.Barrier(6)

    def call() -> None:
        start.wait()
        try:
            governed_call(w.services, a, MSGS, [])
        except TurnAborted:
            pass

    threads = [threading.Thread(target=call) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert w.store.agent_spent(a.id) <= 0.02 + 1e-12


# ---- agent cap: refusal escalates through the gate ----------------------------------

def test_agent_that_cannot_afford_a_call_is_aborted_and_escalated(settings: Settings) -> None:
    w = World(settings, MaxUsageLLM(settings))
    ceo = w.hire("ceo")
    a = w.hire("builder", budget=0.005, reports_to=ceo.id)  # < worst case, > 0
    for _ in range(2):
        with pytest.raises(TurnAborted) as ei:
            governed_call(w.services, a, MSGS, [])
        assert ei.value.reason == "agent_budget_exceeded"
    assert w.llm.calls == 0
    exceeded = w.events(EventType.BUDGET_EXCEEDED)
    assert len(exceeded) == 1 and exceeded[0].payload["scope"] == "agent"
    assert exceeded[0].target_id == a.id
    memos = w.store.list_memos(w.run.id)
    assert len(memos) == 1 and memos[0].to_id == ceo.id


# ---- H3: missing usage is charged ---------------------------------------------------

def test_missing_usage_is_charged_the_reserved_estimate(settings: Settings) -> None:
    w = World(settings, MaxUsageLLM(settings, usage=Usage()))
    a = w.hire("a")
    governed_call(w.services, a, MSGS, [])
    assert w.ledger.company_spent(w.run.id) == pytest.approx(w.worst())
    call = w.events(EventType.LLM_CALL)[-1]
    assert call.payload["estimated"] is True
    assert call.cost_usd == pytest.approx(w.worst())
    charged = w.events(EventType.BUDGET_CHARGED)
    assert len(charged) == 1 and charged[0].cost_usd == pytest.approx(w.worst())
    assert w.ledger.reserved(w.run.id) == 0


def test_fake_llm_usage_still_charged_exactly(settings: Settings) -> None:
    w = World(settings, FakeLLM())
    a = w.hire("a")
    governed_call(w.services, a, MSGS, [])
    assert w.ledger.company_spent(w.run.id) == pytest.approx(0.002)
    call = w.events(EventType.LLM_CALL)[-1]
    assert "estimated" not in call.payload
    assert call.payload["reserved_usd"] == pytest.approx(w.worst())
    assert w.ledger.reserved(w.run.id) == 0


# ---- failure releases the reservation -----------------------------------------------

def test_failed_call_releases_reservation_charges_nothing_and_emits_event(settings: Settings) -> None:
    w = World(settings, MaxUsageLLM(settings, fail=RuntimeError("secret sk-123 in request")),
              cap=0.01)  # room for exactly one worst-case call
    a = w.hire("a")
    for _ in range(3):  # a leaked reservation would make the 2nd attempt Halted
        with pytest.raises(RuntimeError):
            governed_call(w.services, a, MSGS, [])
    assert w.ledger.company_spent(w.run.id) == 0
    assert w.ledger.reserved(w.run.id) == 0
    calls = w.events(EventType.LLM_CALL)
    assert len(calls) == 3
    assert calls[0].payload["error"] == "RuntimeError"
    assert "sk-123" not in str(calls[0].payload)
    assert w.events(EventType.BUDGET_CHARGED) == []


# ---- ledger API ---------------------------------------------------------------------

def test_settle_twice_or_after_release_is_refused(settings: Settings) -> None:
    w = World(settings, None)
    a = w.hire("a")
    r = w.ledger.reserve(w.run.id, a.id, 0.1)
    assert w.ledger.reserved(w.run.id) == pytest.approx(0.1)
    w.ledger.settle(r, FAKE_MODEL, Usage(tokens_in=1000, tokens_out=500))
    with pytest.raises(ValueError):
        w.ledger.settle(r, FAKE_MODEL, Usage(tokens_in=1000, tokens_out=500))
    r2 = w.ledger.reserve(w.run.id, a.id, 0.1)
    w.ledger.release(r2)
    w.ledger.release(r2)  # idempotent
    with pytest.raises(ValueError):
        w.ledger.settle(r2, FAKE_MODEL, Usage(tokens_out=1))
    assert w.ledger.company_spent(w.run.id) == pytest.approx(0.002)


usages = st.builds(Usage, tokens_in=st.integers(0, 5000), tokens_out=st.integers(0, 4096))


@hsettings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    cap=st.floats(0.001, 0.2),
    budgets=st.lists(st.floats(0.001, 0.5), min_size=1, max_size=4),
    steps=st.lists(st.tuples(st.integers(0, 3), st.booleans(), usages), min_size=1, max_size=60),
)
def test_reserve_then_settle_never_exceeds_any_cap(
    settings: Settings, cap: float, budgets: list[float], steps: list[tuple[int, bool, Usage]]
) -> None:
    """Interleaved reservations (some held open, like parallel turns) settled with any usage
    within the reserved worst case never push company or agent spend over its cap."""
    store = InMemoryStore()
    run = store.create_run(Run(goal="g", company_budget_usd=cap))
    agents = [store.add_agent(_spec(run.id, f"a{i}", b), actor_id="system")
              for i, b in enumerate(budgets)]
    ledger = BudgetLedger(store, settings)
    worst = Usage(tokens_in=5000, tokens_out=4096)
    usd = ledger.cost_of(FAKE_MODEL, worst)
    open_: list[Any] = []
    for idx, hold, usage in steps:
        spec = agents[idx % len(agents)]
        try:
            r = ledger.reserve(run.id, spec.id, usd)
        except (Halted, TurnAborted):
            if open_:
                ledger.settle(open_.pop(0), FAKE_MODEL, usage)
            continue
        if hold:
            open_.append(r)
        else:
            ledger.settle(r, FAKE_MODEL, usage)
        assert ledger.company_spent(run.id) + ledger.reserved(run.id) <= cap + 1e-12
    for r in open_:
        ledger.settle(r, FAKE_MODEL, Usage())  # missing usage: charged the full hold
    assert ledger.company_spent(run.id) <= cap + 1e-12
    for spec in agents:
        assert store.agent_spent(spec.id) <= spec.budget_usd + 1e-12


# ---- Plan seats (owner's decision 2026-12-04): a budget exists only where an API bills
# per token. Calls on the owner's Claude or ChatGPT plan cost nothing and are never capped.

@pytest.mark.parametrize("model", ["claude-plan:claude-opus-5-5", "chatgpt:gpt-5.5"])
def test_plan_seats_have_no_budget(tmp_path: Any, model: str) -> None:
    settings = Settings(home=tmp_path)
    w = World(settings, MaxUsageLLM(settings), cap=0.01)
    agent = w.store.add_agent(
        _spec(w.run.id, "ceo", 0.0001).model_copy(update={"model": model}), actor_id="system")
    for _ in range(5):  # each would cost far more than the agent budget and the cap at API prices
        governed_call(w.services, agent, MSGS, [])
    assert w.llm.calls == 5
    assert w.ledger.company_spent(w.run.id) == 0.0
    assert not list(w.store.events.query(w.run.id, types=[EventType.BUDGET_EXCEEDED]))


def test_api_seats_in_the_same_run_are_still_capped(tmp_path: Any) -> None:
    settings = Settings(home=tmp_path)
    settings.prices[FAKE_MODEL] = settings.price_for("anthropic:claude-opus-5-5")
    w = World(settings, MaxUsageLLM(settings), cap=10.0)
    agent = w.hire("builder", budget=0.0001)
    with pytest.raises(TurnAborted):
        for _ in range(5):
            governed_call(w.services, agent, MSGS, [])


def test_plan_test_still_reports_the_api_equivalent_price(tmp_path: Any) -> None:
    s = Settings(home=tmp_path)
    assert s.price_for("claude-plan:claude-opus-5-5") == s.price_for("anthropic:claude-opus-5-5")
