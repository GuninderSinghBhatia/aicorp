"""The LLM router (runtime/llm_router.py), the small-run path in the graph, and builders
as Claude Code sessions (runtime/claude_code_builder.py)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from aicorp import claude_plan
from aicorp.config import ModelPrice, Settings
from aicorp.models.budget import Usage
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run
from aicorp.runtime import claude_code_builder as ccb
from aicorp.runtime import llm_router, router
from aicorp.runtime.company import Company
from aicorp.runtime.llm import LLMResponse
from aicorp.runtime.router import RouteSignals
from aicorp.services import build_services

LADDER = ["t:low", "t:mid", "t:top"]
PLAN = ["claude-plan:claude-haiku-5-5", "claude-plan:claude-sonnet-5-5",
        "claude-plan:claude-opus-5-5"]

SMALL_TRIAGE = {
    "size": "small", "reason": "one sitting",
    "brief": {"summary": "A todo app people would use.", "stack": "React + Vite",
              "features": ["add", "edit", "filter"], "quality_bar": ["empty states"],
              "acceptance_criteria": ["Tasks persist after reload"]},
}


class _Scripted:
    """Answers each tool-bearing call from a table keyed by tool name; plain text else."""

    def __init__(self, replies: dict[str, Any] | None = None) -> None:
        self.replies = replies or {}
        self.calls: list[tuple[str, list[str]]] = []

    def call(self, agent, messages, tools):  # noqa: ANN001, ANN201
        names = [t.get("function", t)["name"] for t in tools]
        self.calls.append((agent.model, names))
        for name in names:
            if name in self.replies:
                return LLMResponse(message=AIMessage(content="", tool_calls=[{
                    "name": name, "args": self.replies[name], "id": "c1", "type": "tool_call"}]),
                    usage=Usage(tokens_in=100, tokens_out=50), model=agent.model)
        return LLMResponse(message=AIMessage(content="ok"),
                           usage=Usage(tokens_in=100, tokens_out=50), model=agent.model)


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    s = Settings(home=tmp_path / "home", routing_ladders=[LADDER, PLAN], **kw)
    for m, p in (("t:low", 1), ("t:mid", 10), ("t:top", 100)):
        s.prices[m] = ModelPrice(input_per_mtok=p, output_per_mtok=p)
    s.role_models.update({"ceo": "t:top", "tester": "t:top", "default": "t:low"})
    s.max_tokens_per_call = 1000
    s.ensure_dirs()
    return s


def _agent(svc: Any, run: Run, *, model: str, role: str = "builder",
           reports_to: str = "owner") -> AgentSpec:
    return svc.store.add_agent(AgentSpec(
        run_id=run.id, name=role, role=role, team="t", parent_id=None, reports_to=reports_to,
        system_prompt="Build it.", tools=[], model=model, budget_usd=10.0, depth=1),
        actor_id="owner")


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    llm_router._reset()


# ---- triage ---------------------------------------------------------------------------


@pytest.mark.parametrize(("goal", "size"), [
    ("Build a todo app", "small"),
    ("A habit tracker with a backend API, user accounts and a database", "medium"),
    ("A multi-tenant SaaS marketplace with payments", "large"),
])
def test_rules_triage_sizes_by_keywords(goal: str, size: str) -> None:
    assert llm_router.rules_triage(goal).size == size


def test_triage_asks_the_middle_rung_and_records_the_brief(tmp_path: Path) -> None:
    llm = _Scripted({llm_router.TRIAGE_TOOL: SMALL_TRIAGE})
    svc = build_services(_settings(tmp_path), llm=llm)
    run = svc.store.create_run(Run(goal="todo app", template="code_company", company_budget_usd=10))
    ceo = _agent(svc, run, model="t:top", role="ceo")
    t = llm_router.triage(svc, run.id, "todo app", ceo)
    assert t.size == "small" and t.brief.stack == "React + Vite"
    assert llm.calls == [("t:mid", [llm_router.TRIAGE_TOOL])]
    evt = svc.store.events.query(run.id, types=[EventType.RUN_TRIAGED])[0]
    assert evt.payload["source"] == "llm" and evt.payload["size"] == "small"
    assert llm_router.run_size(svc, run.id) == "small"
    assert "Tasks persist after reload" in llm_router.brief_text(evt.payload["brief"])


def test_triage_falls_back_to_rules_when_the_model_does_not_answer(tmp_path: Path) -> None:
    svc = build_services(_settings(tmp_path), llm=_Scripted())
    run = svc.store.create_run(Run(goal="g", template="code_company", company_budget_usd=10))
    ceo = _agent(svc, run, model="t:top", role="ceo")
    llm_router.triage(svc, run.id, "Build a todo app", ceo)
    evt = svc.store.events.query(run.id, types=[EventType.RUN_TRIAGED])[0]
    assert evt.payload["source"] == "rules" and evt.payload["size"] == "small"


def test_untriaged_run_is_large(tmp_path: Path) -> None:
    svc = build_services(_settings(tmp_path), llm=_Scripted())
    run = svc.store.create_run(Run(goal="g", template="code_company", company_budget_usd=10))
    assert llm_router.run_size(svc, run.id) == "large"


# ---- turn rating (the "llm" learned signal) ---------------------------------------------


def test_turn_score_uses_the_cheapest_rung_and_caches(tmp_path: Path) -> None:
    llm = _Scripted({llm_router.RATE_TOOL: {"difficulty": "hard"}})
    svc = build_services(_settings(tmp_path), llm=llm)
    run = svc.store.create_run(Run(goal="g", template="code_company", company_budget_usd=10))
    agent = _agent(svc, run, model="t:mid")
    assert llm_router.turn_score(svc, agent, "design the sync engine") == 0.9
    assert llm_router.turn_score(svc, agent, "design the sync engine") == 0.9
    assert llm.calls == [("t:low", [llm_router.RATE_TOOL])]


def test_router_steps_up_on_the_llm_signal(tmp_path: Path) -> None:
    llm = _Scripted({llm_router.RATE_TOOL: {"difficulty": "hard"}})
    svc = build_services(_settings(tmp_path, routing_learned="llm"), llm=llm)
    run = svc.store.create_run(Run(goal="g", template="code_company", company_budget_usd=10))
    agent = _agent(svc, run, model="t:low")
    d = router.route(svc, agent, RouteSignals(role="builder", est_tokens_in=5000, n_tools=3,
                                              brief="race condition in the sync engine"))
    assert d.model == "t:mid" and d.difficulty == "hard"
    assert d.reason.startswith("LLM router") and d.learned_score == 0.9


def test_turn_score_off_the_ladder_is_none(tmp_path: Path) -> None:
    llm = _Scripted()
    svc = build_services(_settings(tmp_path), llm=llm)
    run = svc.store.create_run(Run(goal="g", template="code_company", company_budget_usd=10))
    agent = _agent(svc, run, model="fake:x")
    assert llm_router.turn_score(svc, agent, "anything") is None and llm.calls == []


# ---- the small-run path ----------------------------------------------------------------


def test_small_run_skips_planning_approval_hr_and_meetings(tmp_path: Path) -> None:
    llm = _Scripted({llm_router.TRIAGE_TOOL: SMALL_TRIAGE})
    svc = build_services(_settings(tmp_path), llm=llm)
    company = Company(svc)
    try:
        report = company.start("Build a todo app", budget_usd=10.0)
    finally:
        company.close()
    rid = report.run_id
    roles = sorted(a.role for a in svc.store.list_agents(rid))
    assert roles == ["builder", "ceo", "tester"]  # no HR, no planner, no fixer
    assert not any("propose_org" in names for _, names in llm.calls)  # no CEO planning call
    assert not svc.store.events.query(rid, types=[EventType.HUMAN_INTERRUPT])
    assert not svc.store.events.query(rid, types=[EventType.MEETING_STARTED])
    approved = svc.store.events.query(rid, types=[EventType.ORG_APPROVED])[0]
    assert approved.actor_id == "system"
    builder = next(a for a in svc.store.list_agents(rid) if a.role == "builder")
    task = next(m for m in svc.store.list_memos(rid) if m.kind == "task")
    assert task.to_id == builder.id and "React + Vite" in task.body


def test_medium_run_gets_the_brief_in_the_ceo_plan(tmp_path: Path) -> None:
    medium = {**SMALL_TRIAGE, "size": "medium"}
    llm = _Scripted({llm_router.TRIAGE_TOOL: medium})
    seen: list[str] = []
    inner = llm.call

    def call(agent, messages, tools):  # noqa: ANN001, ANN202
        if any(t.get("function", t)["name"] == "propose_org" for t in tools):
            seen.append("\n".join(str(m.content) for m in messages))
        return inner(agent, messages, tools)

    llm.call = call  # type: ignore[method-assign]
    svc = build_services(_settings(tmp_path), llm=llm)
    company = Company(svc)
    try:
        company.start("A habit tracker with accounts", budget_usd=10.0)
    finally:
        company.close()
    assert seen and "Product brief from the intake desk (job size: medium)" in seen[0]


def test_fake_model_runs_are_not_triaged(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    s.role_models.update({"ceo": "fake:x", "tester": "fake:x", "default": "fake:x"})
    svc = build_services(s, llm=_Scripted())
    company = Company(svc)
    try:
        report = company.start("Build a todo app", budget_usd=10.0)
    finally:
        company.close()
    assert not svc.store.events.query(report.run_id, types=[EventType.RUN_TRIAGED])


# ---- builders as Claude Code sessions --------------------------------------------------


class _Proc:
    def __init__(self, data: dict[str, Any], code: int = 0) -> None:
        self.stdout, self.stderr, self.returncode = json.dumps(data), "", code


def _plan_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: str | None = None):  # noqa: ANN202
    monkeypatch.setattr(claude_plan, "cli_path", lambda: "claude")
    svc = build_services(_settings(tmp_path), llm=_Scripted())
    run = svc.store.create_run(Run(goal="g", template="code_company", company_budget_usd=20))
    svc.workspaces.create(run.id)
    ceo = _agent(svc, run, model="t:top", role="ceo")
    builder = _agent(svc, run, model=PLAN[1], reports_to=ceo.id)
    if size:
        svc.store.events.emit(run.id, EventType.RUN_TRIAGED, "system",
                              payload={**SMALL_TRIAGE, "size": size})
    return svc, run, ceo, builder


def _runner(calls: list[dict[str, Any]], result: str = "Built it.\nSTATUS: DONE"):  # noqa: ANN202
    def run(cmd, **kw):  # noqa: ANN001, ANN202
        calls.append({"cmd": cmd, **kw})
        return _Proc({"result": result, "session_id": "s-1", "num_turns": 7, "usage": {
            "input_tokens": 1000, "cache_creation_input_tokens": 2000,
            "cache_read_input_tokens": 100_000, "output_tokens": 3000}})
    return run


def test_builder_turn_is_a_fenced_claude_code_session(tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _plan_setup(tmp_path, monkeypatch, size="medium")
    calls: list[dict[str, Any]] = []
    inbox = [Memo(run_id=run.id, kind="task", from_id=ceo.id, to_id=builder.id,
                  subject="Build", body="Make the todo app")]
    steps, outcome = ccb.run_builder_turn(svc, run.id, builder, inbox, PLAN[1],
                                          runner=_runner(calls))
    assert (steps, outcome) == (7, "claude code: done")
    cmd = calls[0]["cmd"]
    assert calls[0]["cwd"] == str(svc.workspaces.get(run.id).root)
    for flag in ("--restricted", "--safe-mode", "--strict-mcp-config", "--session-id"):
        assert flag in cmd
    assert cmd[cmd.index("--tools") + 1] == ccb.TOOLS
    assert cmd[cmd.index("--permission-prompts") + 1] == "none"
    assert "Bash(git push*)" in cmd and "Make the todo app" in calls[0]["input"]
    assert "React + Vite" in calls[0]["input"]  # the brief, on the session's first turn
    # Medium run: the manager gets the result; nothing is declared done.
    memo = next(m for m in svc.store.list_memos(run.id) if m.from_id == builder.id)
    assert memo.to_id == ceo.id and "work finished" in memo.subject
    assert not svc.store.get_run(run.id).done_declared
    # Charged cache-aware: 1000 + 1.25*2000 + 0.1*100000 = 13500 in, 3000 out.
    evt = svc.store.events.query(run.id, types=[EventType.LLM_CALL])[-1]
    assert (evt.tokens_in, evt.tokens_out) == (13_500, 3000)
    assert svc.store.events.query(run.id, types=[EventType.BUILDER_SESSION])

    # The next turn resumes the same session.
    ccb.run_builder_turn(svc, run.id, builder, [], PLAN[1], runner=_runner(calls))
    second = calls[1]["cmd"]
    assert second[second.index("--resume") + 1] == "s-1" and "--session-id" not in second


def test_small_run_builder_done_declares_done(tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _plan_setup(tmp_path, monkeypatch, size="small")
    ccb.run_builder_turn(svc, run.id, builder, [], PLAN[1], runner=_runner([]))
    assert svc.store.get_run(run.id).done_declared
    assert not [m for m in svc.store.list_memos(run.id) if m.from_id == builder.id]


def test_blocked_builder_tells_its_manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, run, ceo, builder = _plan_setup(tmp_path, monkeypatch, size="small")
    ccb.run_builder_turn(svc, run.id, builder, [], PLAN[1],
                         runner=_runner([], "Tried.\nSTATUS: BLOCKED: need an API key"))
    memo = next(m for m in svc.store.list_memos(run.id) if m.from_id == builder.id)
    assert memo.to_id == ceo.id and "need an API key" in memo.subject
    assert not svc.store.get_run(run.id).done_declared


def test_applies_only_to_builder_roles_on_the_plan(tmp_path: Path) -> None:
    svc = build_services(_settings(tmp_path), llm=_Scripted())
    run = svc.store.create_run(Run(goal="g", template="code_company", company_budget_usd=10))
    b = _agent(svc, run, model=PLAN[1])
    p = _agent(svc, run, model=PLAN[1], role="planner")
    assert ccb.applies(svc, b, PLAN[1])
    assert not ccb.applies(svc, p, PLAN[1])
    assert not ccb.applies(svc, b, "t:mid")
    svc.settings.builder_engine = "classic"
    assert not ccb.applies(svc, b, PLAN[1])


def test_builder_model_floor_is_the_middle_rung(tmp_path: Path) -> None:
    svc = build_services(_settings(tmp_path), llm=_Scripted())
    assert ccb.builder_model(svc, PLAN[0]) == PLAN[1]
    assert ccb.builder_model(svc, PLAN[2]) == PLAN[2]
    assert ccb.builder_model(svc, "fake:x") == "fake:x"


@pytest.mark.parametrize(("text", "want"), [
    ("done\nSTATUS: DONE", ("DONE", "")),
    ("x\nSTATUS: BLOCKED: no node", ("BLOCKED", "no node")),
    ("STATUS: BLOCKED: a\nlater\nSTATUS: DONE", ("DONE", "")),
    ("no status line", ("UNKNOWN", "")),
])
def test_parse_status(text: str, want: tuple[str, str]) -> None:
    assert ccb.parse_status(text) == want
