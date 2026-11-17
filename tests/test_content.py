"""V3 S3 Content studio: the content_studio template, template-driven parse_proposal,
domain-aware plan messages, select_template and team_agent_specs for content seats."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from langchain_core.messages import AIMessage

from aicorp.config import Settings
from aicorp.errors import Halted
from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM, OrgProposal
from aicorp.models.run import Run
from aicorp.roles import ceo as ceo_mod
from aicorp.roles import templates_store as ts
from aicorp.runtime.fake_llm import FakeLLM, text, tool_call
from aicorp.services import Services, build_services
from aicorp.tools.base import ROLE_TOOLS

CONTENT_SEATS = ("script_writer", "video_editor", "social_manager")
GOAL = "Create a content studio plan: 3 short-video scripts and a posting schedule"


def _content() -> dict[str, Any]:
    return ceo_mod.load_template("content_studio")


# ---- template -------------------------------------------------------------------------


def test_content_template_loads(settings: Settings) -> None:
    t = _content()
    assert t["name"] == "content_studio" and t["domain"] == "content"
    assert ceo_mod.template_domain(t) == "content"
    assert ceo_mod.team_roles(t) == CONTENT_SEATS
    for r in t["roles"]:
        assert r["name"] == r["role"]
        assert set(r["tools"]) <= set(ROLE_TOOLS[r["role"]])
        assert {"send_memo", "read_file", "write_file", "list_files"} <= set(r["tools"])
        assert "run_shell" not in r["tools"] and "run_tests" not in r["tools"]
        assert r["system_prompt"].strip()
    for key in ("ceo", "tester", "hr"):
        assert t[key]["system_prompt"].strip()
    total = sum(t[k]["budget_share"] for k in ("ceo", "tester", "hr")) + sum(
        r["budget_share"] for r in t["roles"])
    assert total == pytest.approx(1 - settings.budget_reserve_fraction)
    rubric = ceo_mod.default_rubric(t)
    assert len(rubric) >= 4 and any("3 seconds" in i for i in rubric)
    # schema compatibility: the default test command is still a valid one
    assert ceo_mod.validate_test_command(t["default_test_command"])


def test_code_template_domain_and_roles() -> None:
    t = ceo_mod.load_template("code_company")
    assert t["domain"] == "code" and ceo_mod.template_domain(t) == "code"
    assert ceo_mod.team_roles(t) == ceo_mod.TEAM_ROLES
    assert ceo_mod.team_roles(None) == ("planner", "builder", "fixer")
    assert ceo_mod.template_domain(None) == "code"
    assert ceo_mod.template_domain({"domain": "weird"}) == "code"
    assert "content_studio" in ceo_mod.builtin_templates()
    assert "code_company" in ceo_mod.builtin_templates()


# ---- parse_proposal -------------------------------------------------------------------


def _content_args(**over: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "roles": [
            {"name": "script_writer", "role": "script_writer", "team": "content",
             "system_prompt": "s", "tools": ["send_memo", "write_file", "run_shell"],
             "budget_usd": 0.2, "can_hire": True, "max_children": 1},
            {"name": "video_editor", "role": "video_editor", "team": "content",
             "system_prompt": "v", "tools": ["write_file", "run_tests"], "budget_usd": 0.1,
             "can_hire": True, "max_children": 2},
            {"name": "social_manager", "role": "social_manager", "team": "content",
             "system_prompt": "m", "tools": ["write_file"], "budget_usd": 0.1},
        ],
        "spec": "Three scripts and a schedule.", "acceptance_criteria": ["three scripts"],
        "rubric": ["Hook in the first 3 seconds", "  ", "Schedule is concrete"],
    }
    args.update(over)
    return args


def _code_args(**over: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "roles": [{"name": r, "role": r, "system_prompt": r, "tools": ["write_file"],
                   "budget_usd": 0.1} for r in ("planner", "builder", "fixer")],
        "spec": "A todo CLI.", "acceptance_criteria": ["add works"],
    }
    args.update(over)
    return args


def test_parse_content_proposal() -> None:
    p = ceo_mod.parse_proposal(tool_call("propose_org", _content_args()), _content())
    assert [r.role for r in p.roles] == list(CONTENT_SEATS)
    tools = {r.name: r.tools for r in p.roles}
    assert tools["script_writer"] == ["send_memo", "write_file"]  # run_shell dropped
    assert tools["video_editor"] == ["write_file"]  # run_tests dropped
    assert p.rubric == ["Hook in the first 3 seconds", "Schedule is concrete"]
    seats = {r.name: r for r in p.roles}
    assert seats["script_writer"].can_hire and seats["script_writer"].max_children == 1
    assert not seats["video_editor"].can_hire and seats["video_editor"].max_children == 0
    assert p.test_command == OrgProposal.model_fields["test_command"].default


def test_content_test_command_not_validated_and_reset() -> None:
    args = _content_args(test_command="rm -rf / ; echo pwned")
    p = ceo_mod.parse_proposal(tool_call("propose_org", args), _content())
    assert p.test_command == _content()["default_test_command"]


def test_content_rubric_falls_back_to_template_default() -> None:
    p = ceo_mod.parse_proposal(tool_call("propose_org", _content_args(rubric=[])), _content())
    assert p.rubric == ceo_mod.default_rubric(_content()) and p.rubric


def test_content_rubric_required_without_default() -> None:
    template = {**_content(), "rubric": []}
    with pytest.raises(ValueError, match="rubric"):
        ceo_mod.parse_proposal(tool_call("propose_org", _content_args(rubric=["", " "])),
                               template)


@pytest.mark.parametrize("args, template_name", [
    (_code_args(), "content_studio"),  # code roles in a content company
    (_content_args(), "code_company"),  # content roles in a code company
    (_content_args(), None),  # no template = code_company roles
    (_content_args(roles=[{"name": "t", "role": "tester", "system_prompt": "x",
                           "tools": [], "budget_usd": 0.1}]), "content_studio"),
    (_content_args(roles=[{"name": "hr", "role": "script_writer", "system_prompt": "x",
                           "tools": [], "budget_usd": 0.1}]), "content_studio"),
    (_content_args(acceptance_criteria=[]), "content_studio"),
    (_content_args(spec=" "), "content_studio"),
])
def test_parse_proposal_rejects_wrong_roles(args: dict[str, Any], template_name: str | None) -> None:
    template = ceo_mod.load_template(template_name) if template_name else None
    with pytest.raises(ValueError):
        ceo_mod.parse_proposal(tool_call("propose_org", args), template)


def test_parse_code_proposal_with_template_still_validates_command() -> None:
    code = ceo_mod.load_template("code_company")
    p = ceo_mod.parse_proposal(tool_call("propose_org", _code_args()), code)
    assert [r.role for r in p.roles] == ["planner", "builder", "fixer"]
    assert p.rubric == []
    with pytest.raises(ValueError, match="metacharacters"):
        ceo_mod.parse_proposal(
            tool_call("propose_org", _code_args(test_command="python -m pytest; rm x")), code)


# ---- plan messages ----------------------------------------------------------------------


def test_plan_messages_explain_the_domain() -> None:
    content = ceo_mod.build_plan_messages("Make videos", _content())
    system, human = content[0].content, content[1].content
    assert "Domain: content" in system and "markdown" in system and "rubric" in system
    assert "script_writer, video_editor and social_manager" in system
    assert "planner" not in system
    assert "Default rubric" in human and "Default test command" not in human
    for item in ceo_mod.default_rubric(_content()):
        assert item in human
    for seat in CONTENT_SEATS:
        assert seat in human
    code = ceo_mod.build_plan_messages("Build a CLI", ceo_mod.load_template("code_company"))
    assert "Domain: code" in code[0].content and "test command" in code[0].content
    assert "planner, builder and fixer" in code[0].content
    assert "Default test command" in code[1].content and "rubric" not in code[1].content


# ---- team_agent_specs -------------------------------------------------------------------


def test_team_agent_specs_for_content_seats(settings: Settings) -> None:
    p = ceo_mod.parse_proposal(tool_call("propose_org", _content_args()), _content())
    ceo = ceo_mod.ceo_agent_spec("r1", settings)
    specs = ceo_mod.team_agent_specs("r1", p, ceo, settings)
    by = {s.name: s for s in specs}
    assert set(by) == set(CONTENT_SEATS)
    for s in specs:
        assert (s.parent_id, s.reports_to, s.depth, s.team) == (ceo.id, ceo.id, 1, "content")
        assert set(s.tools) <= set(ROLE_TOOLS[s.role])
        assert "run_shell" not in s.tools and "run_tests" not in s.tools
    assert by["script_writer"].can_hire and by["script_writer"].max_children == 1
    assert {"hire", "request_retire"} <= set(by["script_writer"].tools)
    assert not by["video_editor"].can_hire and "hire" not in by["video_editor"].tools
    assert sum(s.budget_usd for s in specs) == pytest.approx(0.4)


# ---- select_template --------------------------------------------------------------------


def _planning_run(settings: Settings, llm: FakeLLM, goal: str = GOAL) -> tuple[Services, Run]:
    services = build_services(settings, llm=llm)
    run = services.store.create_run(Run(goal=goal, template="auto", company_budget_usd=1.0))
    services.store.add_agent(ceo_mod.ceo_agent_spec(run.id, settings), actor_id=SYSTEM)
    return services, run


def _choose(name: Any, reason: Any = "fits") -> AIMessage:
    return tool_call("choose_template", {"name": name, "reason": reason})


def test_select_template_picks_via_tool(settings: Settings) -> None:
    llm = FakeLLM({"ceo@select": [_choose("content_studio", "scripts and a schedule")]})
    services, run = _planning_run(settings, llm)
    name, reason = ceo_mod.select_template(services, GOAL)
    assert (name, reason) == ("content_studio", "scripts and a schedule")
    [(who, messages, tools)] = llm.calls
    assert who == "ceo@select"
    assert tools[0]["function"]["name"] == "choose_template"
    enum = tools[0]["function"]["parameters"]["properties"]["name"]["enum"]
    assert {"code_company", "content_studio"} <= set(enum)
    assert GOAL in messages[-1].content and "script_writer" in messages[-1].content
    # the side call is billed to the real CEO (same id) and logged
    ceo = next(a for a in services.store.list_agents(run.id) if a.role == "ceo")
    calls = services.store.events.query(run.id, types=[EventType.LLM_CALL])
    assert [e.actor_id for e in calls] == [ceo.id]
    assert services.store.spend_by_agent(run.id).get(ceo.id, 0) > 0


@pytest.mark.parametrize("reply", [
    _choose("no_such_template"),
    _choose("../code_company"),
    _choose(None),
    tool_call("choose_template", {}),
    tool_call("propose_org", {"name": "content_studio"}),
    text("content_studio please"),
])
def test_select_template_falls_back_on_garbage(settings: Settings, reply: AIMessage) -> None:
    services, _ = _planning_run(settings, FakeLLM({"ceo@select": [reply]}))
    name, reason = ceo_mod.select_template(services, GOAL)
    assert name == "code_company" and reason.startswith("default")


def test_select_template_without_script_or_run_falls_back(settings: Settings) -> None:
    services, _ = _planning_run(settings, FakeLLM())
    assert ceo_mod.select_template(services, GOAL)[0] == "code_company"
    llm = FakeLLM({"ceo@select": [_choose("content_studio")]})
    services = build_services(settings, llm=llm)
    name, reason = ceo_mod.select_template(services, "a goal with no run")
    assert name == "code_company" and "no planning run" in reason and not llm.calls


def test_select_template_offers_saved_templates(settings: Settings) -> None:
    llm = FakeLLM({"ceo@select": [_choose("my_studio")]})
    services, run = _planning_run(settings, llm)
    saved = {**_content(), "name": "my_studio"}
    services.store.save_template("my_studio", yaml.safe_dump(saved), run_id=run.id,
                                 actor_id=SYSTEM)
    assert ceo_mod.select_template(services, GOAL)[0] == "my_studio"
    assert "my_studio" in llm.calls[0][1][-1].content
    resolved = ts.resolve_template(services, "my_studio")
    assert ceo_mod.template_domain(resolved) == "content"


def test_select_template_halts_propagate(settings: Settings) -> None:
    services, run = _planning_run(settings, FakeLLM({"ceo@select": [_choose("content_studio")]}))
    services.store.set_killed(run.id, actor_id="owner", reason="test")
    with pytest.raises(Halted):
        ceo_mod.select_template(services, GOAL)


def test_content_demo_script_shape() -> None:
    from aicorp.demo import DEMOS, build_content_demo_llm
    from aicorp.demo.content_script import RUBRIC, proposal_args

    assert "content" in DEMOS
    p = ceo_mod.parse_proposal(tool_call("propose_org", proposal_args()), _content())
    assert [r.role for r in p.roles] == list(CONTENT_SEATS) and p.rubric == RUBRIC
    llm = build_content_demo_llm()
    assert llm.scripts["ceo@select"][0].tool_calls[0]["args"]["name"] == "content_studio"
    [score] = llm.scripts["tester"]
    assert score.tool_calls[0]["name"] == "submit_scores"
    from aicorp.roles.tester import SubmitScoresArgs

    parsed = SubmitScoresArgs.model_validate(score.tool_calls[0]["args"])
    assert sorted(s.item for s in parsed.scores) == list(range(1, len(RUBRIC) + 1))
    assert "ceo@select" not in build_content_demo_llm(skip_planning=True).scripts
