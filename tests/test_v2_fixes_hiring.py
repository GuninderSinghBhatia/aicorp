"""V2 fix phase (G1): hire validation, reserved names, retire vs in-flight reservations,
live freeze, re-parent depth, HR idle/retire policy, reactivation event, final payroll."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from aicorp.bus.store import SqliteStore
from aicorp.config import FAKE_MODEL, Settings
from aicorp.errors import HireDenied
from aicorp.governance.ledger import BudgetLedger
from aicorp.governance.policies import apply_hr_policies
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import OWNER, AgentSpec
from aicorp.models.run import Run
from aicorp.roles import ceo as ceo_role
from aicorp.roles import hr as hr_role
from aicorp.roles.hr import hr_agent_spec
from tests.fakes import tool_call
from tests.test_hiring import Co, denied, req, spec
from tests.test_runtime import (  # noqa: F401 - `h` is a fixture
    Harness,
    _happy_scripts,
    _proposal,
    h,
    make_ceo,
    make_worker,
)


@pytest.fixture
def co(settings: Settings) -> Co:
    return Co(settings)


# ---- 1. HireRequest validation ----------------------------------------------------------


@pytest.mark.parametrize("role", ["ceo", "tester", "hr", " CEO "])
def test_role_not_allowed(co: Co, role: str) -> None:
    assert denied(co, co.builder, req(role=role)) == "role_not_allowed"


def test_req_max_children_capped(co: Co, settings: Settings) -> None:
    cap = settings.limits.max_children_per_agent
    co.hiring.check(co.ceo, req(can_hire=True, max_children=cap))
    assert denied(co, co.ceo, req(can_hire=True, max_children=cap + 1)) == "max_children"


def test_model_must_be_default_callers_or_role_default(co: Co) -> None:
    co.hiring.check(co.builder, req(model=""))
    co.hiring.check(co.builder, req(model=co.builder.model))
    co.hiring.check(co.builder, req(model=co.settings.model_for_role("intern")))
    assert denied(co, co.builder, req(model="anthropic:claude-opus-9")) == "model_not_allowed"


@pytest.mark.parametrize("name", ["Bob", "1abc", "a b", "", "  ", "x" * 33, "dev!", "é"])
def test_bad_name(co: Co, name: str) -> None:
    assert denied(co, co.builder, req(name)) == "bad_name"


def test_name_is_stripped_and_unique_case_insensitively(co: Co) -> None:
    kid = co.hiring.hire(co.builder, req("  k-1_a  "))
    assert kid.name == "k-1_a"
    co.store.add_agent(spec(co.run.id, "Mixed", parent=co.ceo), actor_id="system")
    assert denied(co, co.builder, req("mixed")) == "name_taken"
    assert denied(co, co.builder, req(" k-1_a")) == "name_taken"


@pytest.mark.parametrize("name", ["ceo", "tester", "hr", "owner", "system"])
def test_reserved_names(co: Co, name: str) -> None:
    assert denied(co, co.builder, req(name)) == "name_taken"


# ---- 2. CEO cannot name a seat "hr"; apply_org's HR add is robust ------------------------


def test_ceo_reserves_hr() -> None:
    assert "hr" in ceo_role._RESERVED_NAMES


def test_proposal_with_hr_seat_rejected() -> None:
    args = {"roles": [{"name": "HR", "role": "builder", "system_prompt": "x",
                       "tools": ["send_memo"], "budget_usd": 0.1}],
            "spec": "s", "acceptance_criteria": ["a"],
            "test_command": "python -m pytest -q"}
    with pytest.raises(ValueError, match="seat name"):
        ceo_role.parse_proposal(tool_call(ceo_role.PROPOSE_ORG_TOOL_NAME, args))


def test_apply_org_skips_hr_when_name_taken(h: Harness,
                                             caplog: pytest.LogCaptureFixture) -> None:
    h.script("ceo", make_ceo(_proposal("hr", "builder")))
    h.script("builder", make_worker())
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    with caplog.at_level(logging.WARNING):
        rep = company.approve(run_id)
    assert rep.status == "finished"
    hrs = [a for a in h.store.list_agents(run_id) if a.name == "hr"]
    assert len(hrs) == 1 and not hrs[0].protected  # the CEO's seat, not the HR agent
    assert any("HR agent not added" in r.getMessage() for r in caplog.records)


# ---- 7. final payroll report --------------------------------------------------------------


def test_finish_emits_final_payroll_report(h: Harness) -> None:
    _happy_scripts(h)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    rep = company.approve(run_id)
    assert rep.status == "finished"
    finals = [e for e in h.events(run_id, EventType.HR_REPORT) if e.payload.get("final")]
    assert len(finals) == 1


def test_finish_survives_payroll_failure(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> None:
        raise RuntimeError("payroll down")

    monkeypatch.setattr(hr_role, "maybe_payroll_report", boom)
    _happy_scripts(h)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    assert company.approve(run_id).status == "finished"


# ---- 3. retire keeps the agent's in-flight reservation ----------------------------------


def test_retire_keeps_in_flight_reservation(settings: Settings) -> None:
    from tests.fakes import InMemoryStore

    store = InMemoryStore()
    co = Co(settings, store=store)
    ledger = BudgetLedger(store, settings)
    co.hiring.ledger = ledger
    kid = co.hiring.hire(co.builder, req("k1", budget=0.05))
    co.spend(kid, 0.01)
    res = ledger.reserve(co.run.id, kid.id, 0.015)
    assert ledger.agent_reserved(kid.id) == pytest.approx(0.015)
    parent_before = co.get("builder").budget_usd
    co.hiring.retire(kid.id, actor_id="hr", reason="r")
    # Refund = 0.05 - 0.01 spent - 0.015 held = 0.025.
    assert co.get("builder").budget_usd == pytest.approx(parent_before + 0.025)
    assert co.get("k1").budget_usd == pytest.approx(0.025)
    # The in-flight call still settles truthfully against the retired agent.
    from aicorp.models.budget import Usage
    ledger.settle(res, FAKE_MODEL, Usage(tokens_in=0, tokens_out=0))
    assert store.agent_spent(kid.id) == pytest.approx(0.025)
    assert ledger.agent_reserved(kid.id) == 0


# ---- 4. live freeze -----------------------------------------------------------------------


def test_live_spend_freezes_hiring_in_check(co: Co, settings: Settings) -> None:
    assert not co.store.get_run(co.run.id).hiring_frozen
    co.spend(co.ceo, settings.freeze_on_fraction * 1.0)  # cap 1.0
    assert denied(co, co.builder, req()) == "hiring_freeze"
    assert co.store.get_run(co.run.id).hiring_frozen
    assert len(co.events(EventType.FREEZE_ON)) == 1
    assert denied(co, co.builder, req()) == "hiring_freeze"
    assert len(co.events(EventType.FREEZE_ON)) == 1  # emitted once


# ---- 5. re-parenting depth ----------------------------------------------------------------


def test_reparented_subtree_effective_depth(co: Co, settings: Settings) -> None:
    settings.limits = settings.limits.model_copy(update={"max_depth": 3})
    mid = co.hiring.hire(co.builder, req("mid", budget=0.1, can_hire=True, max_children=2,
                                         tools=["send_memo", "read_file", "hire"]))
    assert mid.depth == 2
    leaf = co.hiring.hire(mid, req("leaf", budget=0.02, can_hire=True, max_children=1,
                                   tools=["send_memo", "hire"]))
    assert leaf.depth == 3
    assert denied(co, leaf, req("x", budget=0.001, tools=["send_memo"])) == "max_depth"
    co.hiring.retire(mid.id, actor_id="hr", reason="r")
    ev = [e for e in co.events(EventType.AGENT_REPARENTED) if e.target_id == leaf.id]
    assert ev and ev[-1].payload["new_depth"] == 2
    # leaf now sits at effective depth 2 under the builder: its hire lands at depth 3.
    grand = co.hiring.hire(co.get("leaf"), req("g", budget=0.001, tools=["send_memo"]))
    assert grand.depth == 3


def test_reparent_may_exceed_grandparent_max_children(co: Co) -> None:
    mgr = co.store.add_agent(spec(co.run.id, "mgr", parent=co.ceo, max_children=1, budget=0.3),
                             actor_id="system")
    mid = co.hiring.hire(mgr, req("mid", budget=0.1, can_hire=True, max_children=2,
                                  tools=["send_memo", "hire"]))
    co.store.add_agent(spec(co.run.id, "l1", parent=mid, budget=0.01), actor_id="system")
    co.store.add_agent(spec(co.run.id, "l2", parent=mid, budget=0.01), actor_id="system")
    co.hiring.retire(mid.id, actor_id="hr", reason="r")
    assert len(co.store.children_of(mgr.id)) == 2  # allowed: re-parenting is not a hire
    assert denied(co, co.get("mgr"), req("x", budget=0.001)) == "max_children"


# ---- 6. HR policy: idle any, retire only hired agents without open threads ----------------


class _H:
    def __init__(self, settings: Settings, store: Any = None) -> None:
        self.co = Co(settings, store=store)
        c = self.co
        self.hr = c.store.add_agent(hr_agent_spec(c.run.id, settings), actor_id="system")
        self.kid = c.hiring.hire(c.builder, req("k1", budget=0.02))
        c.store.mark_read(c.store.unread_memos(self.kid.id)[0].id, reader_id=self.kid.id)

    def step(self, s: int, *active: AgentSpec) -> list[str]:
        st = self.co.store
        st.set_run_superstep(self.co.run.id, s)
        for a in active:
            st.touch_agent(a.id, s)
        return apply_hr_policies(self.co.services, self.co.run.id, s)

    def status(self, a: AgentSpec) -> str:
        return self.co.store.get_agent(a.id).status


def test_seats_go_idle_but_are_never_retired(settings: Settings) -> None:
    h = _H(settings)
    for s in range(1, 15):
        h.step(s)
    b = h.co.builder.id  # a seat (depth 1): idled, never retired
    assert any(e.target_id == b for e in h.co.events(EventType.AGENT_IDLE))
    assert not any(e.target_id == b for e in h.co.events(EventType.AGENT_RETIRED))
    assert h.status(h.co.builder) != "retired"
    assert h.status(h.kid) == "retired"  # hired during the run (depth 2)


def test_hired_agent_with_open_thread_not_retired(settings: Settings) -> None:
    h = _H(settings)
    c = h.co
    m = c.store.send_memo(Memo(run_id=c.run.id, kind="question", from_id=h.kid.id,
                               to_id=c.builder.id, subject="q", body="?",
                               requires_response=True))
    c.store.mark_read(m.id, reader_id=c.builder.id)
    for s in range(1, 15):
        h.step(s)
    assert h.status(h.kid) == "idle"
    # The reply closes the thread; the kid reads it and may then be retired.
    r = c.store.send_memo(Memo(run_id=c.run.id, kind="answer", from_id=c.builder.id,
                               to_id=h.kid.id, subject="a", body="!", thread_id=m.thread_id))
    c.store.mark_read(r.id, reader_id=h.kid.id)
    for s in range(15, 30):
        h.step(s)
    assert h.status(h.kid) == "retired"


def test_received_open_thread_blocks_retirement(settings: Settings) -> None:
    h = _H(settings)
    c = h.co
    m = c.store.send_memo(Memo(run_id=c.run.id, kind="question", from_id=c.builder.id,
                               to_id=h.kid.id, subject="q", body="?", requires_response=True))
    c.store.mark_read(m.id, reader_id=h.kid.id)
    for s in range(1, 15):
        h.step(s)
    assert h.status(h.kid) == "idle"


def test_reactivation_emits_event(settings: Settings) -> None:
    h = _H(settings)
    c = h.co
    for s in range(1, 4):
        h.step(s)
    assert h.status(c.builder) == "idle"
    c.store.send_memo(Memo(run_id=c.run.id, kind="task", from_id=OWNER, to_id=c.builder.id,
                           subject="s", body="b"))
    h.step(4)
    assert h.status(c.builder) == "active"
    ev = c.events(EventType.AGENT_REACTIVATED)
    assert [e.target_id for e in ev] == [c.builder.id]
    assert ev[0].actor_id == h.hr.id


@pytest.mark.parametrize("make", ["memory", "sqlite"])
def test_store_reactivated_only_from_idle(tmp_path: Any, make: str) -> None:
    from tests.fakes import InMemoryStore

    store: Any = InMemoryStore() if make == "memory" else SqliteStore(tmp_path / "s.sqlite")
    run = store.create_run(Run(goal="g", company_budget_usd=1.0))
    a = store.add_agent(spec(run.id, "a"), actor_id="system")
    store.set_agent_status(a.id, "active", actor_id="system")  # active -> active: no event
    store.set_agent_status(a.id, "idle", actor_id="system", reason="i")
    store.set_agent_status(a.id, "active", actor_id="hr", reason="new memo")
    ev = store.events.query(run.id, types=[EventType.AGENT_REACTIVATED])
    assert len(ev) == 1 and ev[0].target_id == a.id and ev[0].payload["reason"] == "new memo"
