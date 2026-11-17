"""S4 roles tests: template, CEO planning helpers, budgets, turn prompts, tester."""

from __future__ import annotations

import hashlib

from typing import Any

import pytest
from hypothesis import given, settings as hsettings
from hypothesis import strategies as st
from langchain_core.messages import AIMessage

from aicorp.config import FAKE_MODEL, Settings
from aicorp.errors import Halted
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import Limits, OrgProposal, RoleProposal
from aicorp.models.run import Run, Verdict
from aicorp.roles import ceo as ceo_mod
from aicorp.roles.prompts import build_turn_messages
from aicorp.roles.tester import run_tester
from aicorp.tools.base import ROLE_TOOLS
from tests.fakes import FakeLLM, text, tool_call
from tests.test_tools import FAILING_TEST, PASSING_TEST, Company

# ---- template and CEO specs ----------------------------------------------------------


def test_template_loads_with_shares_within_reserve(settings: Settings) -> None:
    t = ceo_mod.load_template("code_company")
    roles = {r["role"]: r for r in t["roles"]}
    assert set(roles) == {"planner", "builder", "fixer"}
    for r in t["roles"]:
        assert set(r["tools"]) <= set(ROLE_TOOLS[r["role"]])
        assert r["system_prompt"].strip()
    total = t["ceo"]["budget_share"] + t["tester"]["budget_share"] + t.get("hr", {}).get("budget_share", 0) + sum(
        r["budget_share"] for r in t["roles"])
    assert total <= 1 - settings.budget_reserve_fraction + 1e-9


@pytest.mark.parametrize("name", ["nope", "../code_company", "code_company.yaml", ""])
def test_unknown_template(name: str) -> None:
    with pytest.raises(FileNotFoundError):
        ceo_mod.load_template(name)


def test_ceo_and_tester_specs(settings: Settings) -> None:
    c = ceo_mod.ceo_agent_spec("r1", settings)
    assert (c.role, c.depth, c.parent_id, c.reports_to, c.protected) == ("ceo", 0, None, "owner", False)
    assert c.tools == ROLE_TOOLS["ceo"] and c.model == settings.model_for_role("ceo")
    assert 0 < c.budget_usd < settings.limits.company_budget_usd
    t = ceo_mod.tester_agent_spec("r1", settings)
    assert (t.role, t.depth, t.parent_id, t.reports_to, t.protected) == ("tester", 0, None, "owner", True)
    assert t.tools == ROLE_TOOLS["tester"]
    assert "write_file" not in t.tools and "send_memo" not in t.tools and "run_shell" not in t.tools


def test_propose_org_schema_and_plan_messages() -> None:
    schema = ceo_mod.propose_org_tool_schema()
    assert schema["function"]["name"] == "propose_org"
    assert schema["function"]["parameters"] == OrgProposal.model_json_schema()
    msgs = ceo_mod.build_plan_messages("Build a todo CLI", ceo_mod.load_template("code_company"))
    assert len(msgs) == 2
    assert "propose_org" in msgs[0].content and "Build a todo CLI" in msgs[1].content
    for role in ("planner", "builder", "fixer"):
        assert role in msgs[1].content


def _proposal_args(**over: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "roles": [
            {"name": "planner", "role": "planner", "system_prompt": "p",
             "tools": ["send_memo", "write_file", "run_shell", "declare_done"], "budget_usd": 0.1},
            {"name": "builder", "role": "builder", "system_prompt": "b",
             "tools": ["write_file", "run_tests", "made_up"], "budget_usd": 0.2},
            {"name": "fixer", "role": "fixer", "system_prompt": "f",
             "tools": ["run_tests"], "budget_usd": 0.1},
        ],
        "spec": "A todo CLI.", "acceptance_criteria": ["add works"],
    }
    args.update(over)
    return args


def test_parse_proposal_good_drops_disallowed_tools() -> None:
    p = ceo_mod.parse_proposal(tool_call("propose_org", _proposal_args()))
    tools = {r.name: r.tools for r in p.roles}
    assert tools["planner"] == ["send_memo", "write_file"]
    assert tools["builder"] == ["write_file", "run_tests"]
    assert p.test_command == OrgProposal.model_fields["test_command"].default


@pytest.mark.parametrize("msg", [
    AIMessage(content="here is my plan"),
    tool_call("send_memo", {"to": "x"}),
    tool_call("propose_org", {"spec": "s"}),  # missing roles / criteria
    tool_call("propose_org", _proposal_args(roles=[])),
    tool_call("propose_org", _proposal_args(acceptance_criteria=[])),
    tool_call("propose_org", _proposal_args(roles=[{"name": "t", "role": "tester", "system_prompt": "x",
                                                     "tools": [], "budget_usd": 0.1}])),
    tool_call("propose_org", _proposal_args(roles=[
        {"name": "b", "role": "builder", "system_prompt": "x", "tools": [], "budget_usd": 0.1},
        {"name": "b", "role": "fixer", "system_prompt": "x", "tools": [], "budget_usd": 0.1}])),
    tool_call("propose_org", _proposal_args(roles=[{"name": "tester", "role": "builder",
                                                     "system_prompt": "x", "tools": [], "budget_usd": 0.1}])),
    tool_call("propose_org", _proposal_args(roles=[{"name": "b", "role": "builder", "system_prompt": "x",
                                                     "tools": [], "budget_usd": -1}])),
])
def test_parse_proposal_bad(msg: AIMessage) -> None:
    with pytest.raises(ValueError):
        ceo_mod.parse_proposal(msg)


def _usable(settings: Settings) -> float:
    return settings.limits.company_budget_usd * (1 - settings.budget_reserve_fraction)


def test_team_budgets_unchanged_when_they_fit(settings: Settings) -> None:
    p = ceo_mod.parse_proposal(tool_call("propose_org", _proposal_args()))
    c = ceo_mod.ceo_agent_spec("r1", settings)
    team = ceo_mod.team_agent_specs("r1", p, c, settings)
    assert [a.budget_usd for a in team] == [0.1, 0.2, 0.1]
    for a in team:
        assert (a.parent_id, a.reports_to, a.depth, a.protected) == (c.id, c.id, 1, False)
        assert a.model == settings.model_for_role(a.role)


def test_team_budgets_scaled_down_proportionally(settings: Settings) -> None:
    p = ceo_mod.parse_proposal(tool_call("propose_org", _proposal_args()))
    for r, b in zip(p.roles, [10.0, 20.0, 10.0], strict=True):
        r.budget_usd = b
    c = ceo_mod.ceo_agent_spec("r1", settings)
    t = ceo_mod.tester_agent_spec("r1", settings)
    team = ceo_mod.team_agent_specs("r1", p, c, settings)
    from aicorp.roles.hr import hr_agent_spec  # V2: HR's seat also comes out of the cap
    hr = hr_agent_spec("r1", settings)
    total = c.budget_usd + t.budget_usd + hr.budget_usd + sum(a.budget_usd for a in team)
    assert total <= _usable(settings) + 1e-9
    assert total == pytest.approx(_usable(settings), abs=1e-5)
    assert team[1].budget_usd == pytest.approx(2 * team[0].budget_usd, abs=1e-5)


@hsettings(max_examples=200, deadline=None)
@given(cap=st.floats(0.01, 1000), reserve=st.floats(0, 0.5),
       budgets=st.lists(st.floats(0.0001, 1e6), min_size=1, max_size=6))
def test_budget_scaling_never_exceeds_cap(cap: float, reserve: float, budgets: list[float]) -> None:
    s = Settings(home="unused", limits=Limits(company_budget_usd=cap), budget_reserve_fraction=reserve,
                 role_models={"default": FAKE_MODEL})
    p = OrgProposal(roles=[RoleProposal(name=f"b{i}", role="builder", system_prompt="x",
                                        tools=["write_file"], budget_usd=b)
                           for i, b in enumerate(budgets)],
                    spec="s", acceptance_criteria=["c"])
    c = ceo_mod.ceo_agent_spec("r", s)
    t = ceo_mod.tester_agent_spec("r", s)
    team = ceo_mod.team_agent_specs("r", p, c, s)
    assert all(a.budget_usd >= 0 for a in team)
    assert c.budget_usd + t.budget_usd + sum(a.budget_usd for a in team) <= cap * (1 - reserve) + 1e-6


# ---- turn prompts --------------------------------------------------------------------


def test_build_turn_messages_contract(settings: Settings) -> None:
    co = Company(settings)
    builder, planner = co.agent("builder"), co.agent("planner")
    memo = Memo(run_id=co.run.id, kind="task", from_id=planner.id, to_id=builder.id,
                subject="Build it", body="Follow PLAN.md", artifact_refs=["01ART"])
    run = co.store.get_run(co.run.id)
    msgs = build_turn_messages(builder, run, [memo], ["PLAN.md", "SPEC.md"], 0.1234,
                               co.store.list_agents(co.run.id))
    sys_txt, human = msgs[0].content, msgs[1].content
    assert "You report to ceo" in sys_txt and "$0.1234" in sys_txt
    assert "run_tests" in sys_txt and "Add two numbers." in sys_txt and "add(1, 2) == 3" in sys_txt
    assert "planner (planner)" in sys_txt and "ceo (ceo)" in sys_txt
    assert "tester" not in sys_txt.split("Colleagues")[1].split("\n")[0]
    assert "200 words" in sys_txt and "spec_gap" in sys_txt and "status memo" in sys_txt
    assert "from planner [task] Build it" in human and "Follow PLAN.md" in human and "01ART" in human
    assert "PLAN.md" in human and "SPEC.md" in human
    ceo_msgs = build_turn_messages(co.agent("ceo"), run, [], [], 0.5, co.store.list_agents(co.run.id))
    assert "You report to the owner" in ceo_msgs[0].content and "Inbox: (empty)" in ceo_msgs[1].content


# ---- tester --------------------------------------------------------------------------


def _review(passed: bool, failures: list[str] | None = None) -> AIMessage:
    return tool_call("submit_review", {"passed": passed, "failures": failures or []})


def _tester_co(settings: Settings, *items: Any, files: dict[str, str] | None = None) -> Company:
    co = Company(settings, FakeLLM({"tester": list(items)}))
    for path, content in (files or {"tests/test_ok.py": PASSING_TEST}).items():
        co.ws.write_text(path, content)
    _record_acceptance_suite(co)
    return co


def _record_acceptance_suite(co: Company) -> None:
    """A code verdict needs the tester's acceptance suite (V3 fix): record a passing visible
    one the way prepare_tests would, without an extra LLM call."""
    rel = "acceptance_tests/test_acceptance_ok.py"
    co.ws.write_text(rel, PASSING_TEST)
    sha = hashlib.sha256((co.ws.root / rel).read_bytes()).hexdigest()
    co.store.events.emit(co.run.id, EventType.TEST_PREPARED, co.tester.id, payload={
        "kind": "code", "visible": [rel], "hidden_count": 0, "rejected": 0,
        "visible_sha256": {rel: sha}, "domain": "code"})


def _verdict_event(co: Company) -> Verdict:
    ev = co.events(EventType.TEST_VERDICT)
    assert len(ev) == 1 and ev[0].actor_id == co.tester.id
    return Verdict.model_validate(ev[0].payload)


def test_tester_pass(settings: Settings) -> None:
    co = _tester_co(settings, _review(True))
    v = run_tester(co.services, co.run.id)
    assert v.passed and v.exit_code == 0 and v.review_passed and v.attempt == 1
    assert "passed" in v.output_tail
    assert _verdict_event(co) == v
    types = [e.type for e in co.events(EventType.TEST_STARTED, EventType.LLM_CALL, EventType.TEST_VERDICT)]
    assert types == [EventType.TEST_STARTED, EventType.LLM_CALL, EventType.TEST_VERDICT]
    memos = co.store.unread_memos(co.ceo.id)
    assert len(memos) == 1 and memos[0].kind == "review" and memos[0].from_id == co.tester.id
    assert "PASSED" in memos[0].subject
    assert co.store.get_run(co.run.id).tester_attempts == 1


def test_tester_real_failing_exit_code_fails_even_if_review_passes(settings: Settings) -> None:
    co = _tester_co(settings, _review(True), files={"tests/test_bad.py": FAILING_TEST})
    v = run_tester(co.services, co.run.id)
    assert not v.passed and v.exit_code == 1 and v.review_passed
    assert any("exited with code 1" in f for f in v.failures)
    assert "FAILED" in co.store.unread_memos(co.ceo.id)[0].subject


def test_tester_review_failure_fails(settings: Settings) -> None:
    co = _tester_co(settings, _review(False, ["no CLI entry point"]))
    v = run_tester(co.services, co.run.id)
    assert not v.passed and v.exit_code == 0 and not v.review_passed
    assert v.failures == ["no CLI entry point"]
    assert "no CLI entry point" in co.store.unread_memos(co.ceo.id)[0].body


def test_tester_without_submit_review_fails_review(settings: Settings) -> None:
    co = _tester_co(settings, text("Looks good to me!"))
    v = run_tester(co.services, co.run.id)
    assert not v.passed and v.exit_code == 0 and not v.review_passed
    assert any("submit_review" in f for f in v.failures)


def test_tester_cannot_write_and_never_sees_memos(settings: Settings) -> None:
    sneaky = tool_call("write_file", {"path": "tests/test_ok.py", "content": "broken"},
                       ("submit_review", {"passed": True}))
    co = _tester_co(settings, sneaky)
    co.store.send_memo(Memo(run_id=co.run.id, kind="status", from_id=co.agent("builder").id,
                            to_id=co.ceo.id, subject="TOP-SECRET-MEMO", body="TEAM-ONLY"))
    v = run_tester(co.services, co.run.id)
    assert v.passed
    assert co.ws.read_text("tests/test_ok.py") == PASSING_TEST
    assert not co.events(EventType.ARTIFACT_WRITTEN, EventType.TOOL_CALL)
    name, messages, tools = co.services.llm.calls[-1]  # type: ignore[attr-defined]
    assert name == "tester"
    assert [t["function"]["name"] for t in tools] == ["submit_review"]
    seen = "\n".join(str(m.content) for m in messages)
    assert "TOP-SECRET-MEMO" not in seen and "TEAM-ONLY" not in seen
    assert "def test_ok" in seen and "add(1, 2) == 3" in seen
    # The tester's tools in the registry cannot write either.
    assert not co.call("tester", "write_file", {"path": "x.py", "content": "x"}).ok
    assert not co.call("tester", "run_shell", {"cmd": "echo x > x.py"}).ok
    assert not (co.ws.root / "x.py").exists()


def test_tester_attempts_increment(settings: Settings) -> None:
    co = _tester_co(settings, _review(True), _review(True))
    assert run_tester(co.services, co.run.id).attempt == 1
    assert run_tester(co.services, co.run.id).attempt == 2


def test_tester_halts_on_killed_run(settings: Settings) -> None:
    co = _tester_co(settings, _review(True))
    co.services.killswitch.engage(co.run.id, reason="owner")
    with pytest.raises(Halted):
        run_tester(co.services, co.run.id)
    assert not co.events(EventType.TEST_STARTED, EventType.TEST_VERDICT)


def test_run_without_approved_proposal_is_rejected(settings: Settings) -> None:
    co = Company(settings)
    run = co.store.create_run(Run(goal="g2", company_budget_usd=1.0))
    co.services.workspaces.create(run.id)
    co.store.add_agent(ceo_mod.tester_agent_spec(run.id, settings), actor_id="system")
    with pytest.raises(ValueError):
        run_tester(co.services, run.id)


# ---- V2: hiring seats (can_hire / max_children) ------------------------------------------


def _hiring_args(**builder: Any) -> dict[str, Any]:
    args = _proposal_args()
    args["roles"][1].update(builder)
    return args


def test_parse_proposal_can_hire_capped_and_normalized() -> None:
    p = ceo_mod.parse_proposal(tool_call("propose_org", _hiring_args(can_hire=True, max_children=10)))
    b = next(r for r in p.roles if r.name == "builder")
    assert (b.can_hire, b.max_children) == (True, Limits(company_budget_usd=1).max_children_per_agent)
    p = ceo_mod.parse_proposal(tool_call("propose_org", _hiring_args(can_hire=True, max_children=0)))
    assert next(r for r in p.roles if r.name == "builder").can_hire is False
    p = ceo_mod.parse_proposal(tool_call("propose_org", _hiring_args(can_hire=False, max_children=3)))
    b = next(r for r in p.roles if r.name == "builder")
    assert (b.can_hire, b.max_children) == (False, 0)
    with pytest.raises(ValueError):  # validate_test_command still applies
        ceo_mod.parse_proposal(tool_call("propose_org", _hiring_args() | {"test_command": "rm -rf /"}))


def test_team_agent_specs_gate_hiring_tools(settings: Settings) -> None:
    args = _hiring_args(can_hire=True, max_children=3)
    args["roles"][0]["tools"] += ["hire", "request_retire"]  # planner asks for them, no can_hire
    p = ceo_mod.parse_proposal(tool_call("propose_org", args))
    c = ceo_mod.ceo_agent_spec("r1", settings)
    team = {a.name: a for a in ceo_mod.team_agent_specs("r1", p, c, settings)}
    b = team["builder"]
    assert (b.can_hire, b.max_children) == (True, 3)
    assert "hire" in b.tools and "request_retire" in b.tools  # given even if not proposed
    for name in ("planner", "fixer"):
        a = team[name]
        assert (a.can_hire, a.max_children) == (False, 0)
        assert "hire" not in a.tools and "request_retire" not in a.tools
    tight = settings.model_copy(update={"limits": settings.limits.model_copy(
        update={"max_children_per_agent": 1})})
    assert {a.name: a.max_children for a in ceo_mod.team_agent_specs("r1", p, c, tight)}["builder"] == 1
    flat = settings.model_copy(update={"limits": settings.limits.model_copy(update={"max_depth": 1})})
    b = next(a for a in ceo_mod.team_agent_specs("r1", p, c, flat) if a.name == "builder")
    assert (b.can_hire, "hire" in b.tools) == (False, False)


def test_ceo_spec_can_hire_with_seat_count(settings: Settings) -> None:
    c = ceo_mod.ceo_agent_spec("r1", settings)
    seats = [r for r in ceo_mod.load_template("code_company")["roles"] if not r.get("optional")]
    assert (c.can_hire, c.max_children) == (True, len(seats)) and len(seats) == 3


def test_plan_messages_name_hiring_seats_and_limits() -> None:
    t = ceo_mod.load_template("code_company")
    t["limits"] = {"max_depth": 2, "max_agents": 9, "max_children_per_agent": 1}
    system, human = ceo_mod.build_plan_messages("Build a todo CLI", t)
    assert "max depth 2" in system.content and "at most 9 agents" in system.content
    assert "at most 1 sub-agents per seat" in system.content
    assert "Seats that may hire in this template: builder" in human.content
    assert '"max_children": 1' in human.content  # template's 2 capped at the limit


def test_team_budgets_leave_room_for_ceo_tester_and_hr(settings: Settings) -> None:
    """CEO + tester + HR + team never exceed cap * (1 - reserve), even with greedy seats."""
    from aicorp.models.org import OrgProposal, RoleProposal
    from aicorp.roles.hr import hr_agent_spec

    greedy = OrgProposal(
        roles=[RoleProposal(name=n, role=n, system_prompt="x", tools=["send_memo"], budget_usd=5.0)
               for n in ("planner", "builder", "fixer")],
        spec="s", acceptance_criteria=["a"])
    ceo = ceo_mod.ceo_agent_spec("r", settings)
    team = ceo_mod.team_agent_specs("r", greedy, ceo, settings)
    total = (ceo.budget_usd + ceo_mod.tester_agent_spec("r", settings).budget_usd
             + hr_agent_spec("r", settings).budget_usd + sum(a.budget_usd for a in team))
    assert total <= settings.limits.company_budget_usd * (1 - settings.budget_reserve_fraction) + 1e-9
