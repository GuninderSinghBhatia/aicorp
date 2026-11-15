"""S1 Hiring property tests (V2 acceptance): no sequence of hires, interleaved with
retirements and spend, exceeds limits.max_agents, limits.max_depth or the company cap."""

from __future__ import annotations

import random
import threading

from hypothesis import HealthCheck, event, given, settings as hsettings
from hypothesis import strategies as st

from aicorp.config import FAKE_MODEL, Settings
from aicorp.errors import HireDenied, ToolDenied
from aicorp.governance.hiring import HiringManager
from aicorp.models.budget import LedgerEntry
from aicorp.models.org import AgentSpec, HireRequest, Limits
from aicorp.models.run import Run
from aicorp.tools.base import ROLE_TOOLS
from tests.fakes import FlatLedger, InMemoryStore
from tests.test_hiring import ReparentStore

CAP = 1.0
ALL = ["send_memo", "read_file", "write_file", "list_files", "run_shell", "run_tests",
       "declare_done", "hire", "request_retire"]


def seed(store: InMemoryStore, max_agents: int, max_depth: int) -> tuple[Settings, Run]:
    settings = Settings(home=".", limits=Limits(company_budget_usd=CAP, max_agents=max_agents,
                                                max_depth=max_depth),
                        role_models={"default": FAKE_MODEL})
    run = store.create_run(Run(goal="g", company_budget_usd=CAP))
    ceo = store.add_agent(AgentSpec(
        run_id=run.id, name="ceo", role="ceo", team="exec", parent_id=None, reports_to="owner",
        system_prompt="x", tools=ROLE_TOOLS["ceo"], model=FAKE_MODEL, budget_usd=0.6,
        can_hire=True, max_children=4, depth=0), actor_id="system")
    store.add_agent(AgentSpec(
        run_id=run.id, name="tester", role="tester", team="qa", parent_id=None,
        reports_to="owner", system_prompt="x", tools=ROLE_TOOLS["tester"], model=FAKE_MODEL,
        budget_usd=0.2, depth=0, protected=True), actor_id="system")
    assert ceo.budget_usd + 0.2 <= CAP
    return settings, run


def committed(store: InMemoryStore, run_id: str) -> float:
    """Live allocations plus what retired agents actually spent."""
    agents = store.list_agents(run_id)
    live = sum(a.budget_usd for a in agents if a.status != "retired")
    dead = sum(store.agent_spent(a.id) for a in agents if a.status == "retired")
    return live + dead


def assert_invariants(store: InMemoryStore, run_id: str, s: Settings) -> None:
    agents = store.list_agents(run_id)
    live = [a for a in agents if a.status != "retired"]
    assert len(live) <= s.limits.max_agents
    assert all(a.depth <= s.limits.max_depth for a in agents)
    assert committed(store, run_id) <= CAP + 1e-9
    # The tree never hands out more than it holds: no live agent has a negative budget.
    assert all(a.budget_usd >= 0 for a in agents)
    # Live agents never report to a retired one (re-parenting).
    by_id = {a.id: a for a in agents}
    assert all(by_id[a.parent_id].status != "retired" for a in live if a.parent_id)


op = st.one_of(
    # hire: caller index, budget as a fraction of the caller's remaining allocation (above
    # 0.9 is over the reserve), bitmask over the caller's tools, extra tool or None,
    # can_hire, max_children.
    st.tuples(st.just("hire"), st.integers(0, 50), st.floats(0.01, 1.2),
              st.integers(0, 511), st.none() | st.sampled_from(ALL),
              st.booleans(), st.integers(0, 4)),
    st.tuples(st.just("hire"), st.integers(0, 50), st.floats(0.01, 1.2),
              st.integers(0, 511), st.none(), st.just(True), st.integers(1, 4)),
    st.tuples(st.just("retire"), st.integers(0, 50)),
    st.tuples(st.just("spend"), st.integers(0, 50), st.floats(0.0, 0.2)),
    st.tuples(st.just("freeze"), st.sampled_from([False, False, False, True])),
)


@hsettings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(max_agents=st.integers(2, 10), max_depth=st.integers(1, 4),
       ops=st.lists(op, min_size=1, max_size=60))
def test_no_hire_sequence_exceeds_limits(max_agents: int, max_depth: int,
                                         ops: list[tuple]) -> None:
    store = ReparentStore()
    s, run = seed(store, max_agents, max_depth)
    hiring = HiringManager(store, FlatLedger(store, s), s)
    n = 0
    for o in ops:
        agents = store.list_agents(run.id)
        if o[0] == "hire" and o[1] % 4:  # mostly pick a live manager, sometimes anyone
            agents = [a for a in agents if a.can_hire and a.status != "retired"] or agents
        pick = agents[o[1] % len(agents)] if o[0] in ("hire", "retire", "spend") else None
        if o[0] == "hire":
            _, _, frac, mask, extra, can_hire, max_children = o
            tools = [t for i, t in enumerate(pick.tools) if mask >> i & 1]
            if extra is not None:
                tools.append(extra)
            remaining = pick.budget_usd - store.agent_spent(pick.id)
            n += 1
            try:
                kid = hiring.hire(pick, HireRequest(
                    name=f"a{n}", role="intern", system_prompt="x", tools=sorted(set(tools)),
                    budget_usd=max(frac * remaining, 1e-6), can_hire=can_hire,
                    max_children=max_children,
                    task_subject="t", task_body="b"))
                assert kid.depth == hiring.effective_depth(pick) + 1 <= max_depth
                event("hired")
            except HireDenied as e:
                event(f"denied:{e.reason}")
        elif o[0] == "retire":
            try:
                hiring.retire(pick.id, actor_id="hr", reason="prop")
            except ToolDenied:
                assert pick.protected or pick.role == "ceo" or pick.status == "retired"
        elif o[0] == "spend":
            # Agents never spend past their remaining allocation (the ledger's job).
            room = pick.budget_usd - store.agent_spent(pick.id)
            usd = min(o[2], max(room, 0.0))
            if pick.status != "retired" and usd > 0:
                store.add_ledger_entry(LedgerEntry(run_id=run.id, agent_id=pick.id,
                                                   model=FAKE_MODEL, tokens_in=0, tokens_out=0,
                                                   usd=usd))
        else:
            store.set_hiring_frozen(run.id, o[1], actor_id="hr", reason="prop")
        assert_invariants(store, run.id, s)


@hsettings(max_examples=15, deadline=None)
@given(seed_=st.integers(0, 10_000), max_agents=st.integers(3, 12))
def test_parallel_hires_and_retirements_respect_limits(seed_: int, max_agents: int) -> None:
    store = ReparentStore()
    s, run = seed(store, max_agents, 3)
    hiring = HiringManager(store, FlatLedger(store, s), s)
    rng = random.Random(seed_)
    barrier = threading.Barrier(6)

    def worker(w: int) -> None:
        r = random.Random(rng.random())
        barrier.wait()
        for i in range(15):
            agents = store.list_agents(run.id)
            pick = r.choice(agents)
            try:
                if r.random() < 0.8:
                    hiring.hire(pick, HireRequest(
                        name=f"w{w}_{i}", role="intern", system_prompt="x",
                        tools=["send_memo", "hire"], budget_usd=r.uniform(0.001, 0.3),
                        can_hire=True, max_children=3, task_subject="t", task_body="b"))
                else:
                    hiring.retire(pick.id, actor_id="hr", reason="prop")
            except ToolDenied:  # includes HireDenied
                pass

    threads = [threading.Thread(target=worker, args=(w,)) for w in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert_invariants(store, run.id, s)
    # Budgets are only moved, never created: total committed equals the seed total.
    assert abs(committed(store, run.id) - 0.8) < 1e-9
