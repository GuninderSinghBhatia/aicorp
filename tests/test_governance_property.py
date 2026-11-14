"""S2 Governance property test: gate.check-then-charge never overshoots the company cap
by more than one call's cost."""

from __future__ import annotations

from hypothesis import HealthCheck, given, settings as hsettings
from hypothesis import strategies as st

from aicorp.config import FAKE_MODEL, Settings
from aicorp.errors import Halted, TurnAborted
from aicorp.governance.gate import GovernanceGate
from aicorp.governance.killswitch import DbKillSwitch
from aicorp.governance.ledger import BudgetLedger
from aicorp.models.budget import Usage
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run
from tests.fakes import InMemoryStore

usages = st.builds(Usage, tokens_in=st.integers(0, 200_000), tokens_out=st.integers(0, 100_000))


@hsettings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    cap=st.floats(0.01, 1.0),
    budgets=st.lists(st.floats(0.001, 2.0), min_size=1, max_size=4),
    steps=st.lists(st.tuples(st.integers(0, 3), usages), min_size=1, max_size=60),
)
def test_check_then_charge_never_exceeds_cap_plus_one_call(
    settings: Settings, cap: float, budgets: list[float], steps: list[tuple[int, Usage]]
) -> None:
    store = InMemoryStore()
    run = store.create_run(Run(goal="g", company_budget_usd=cap))
    agents = [
        store.add_agent(AgentSpec(run_id=run.id, name=f"a{i}", role="builder", team="eng",
                                  parent_id=None, reports_to="owner", system_prompt="x",
                                  tools=[], model=FAKE_MODEL, budget_usd=b, depth=1),
                        actor_id="system")
        for i, b in enumerate(budgets)
    ]
    ledger = BudgetLedger(store, settings)
    gate = GovernanceGate(store, ledger, DbKillSwitch(store))
    halted = False
    for idx, usage in steps:
        spec = agents[idx % len(agents)]
        try:
            gate.check(spec)
        except TurnAborted:
            continue
        except Halted as h:
            assert h.reason == "company_budget_exceeded"
            halted = True
            continue
        assert not halted, "gate let a call through after the company halted"
        cost = ledger.cost_of(FAKE_MODEL, usage)
        ledger.charge(run.id, spec.id, FAKE_MODEL, usage)
        assert ledger.company_spent(run.id) <= cap + cost + 1e-12
        assert ledger.agent_remaining(spec) >= -cost - 1e-12
