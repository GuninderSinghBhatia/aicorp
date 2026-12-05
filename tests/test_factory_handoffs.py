"""Software factory Tasks 5 and 10: typed handoffs, questions and uncertainty."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aicorp import claude_plan
from aicorp.config import ModelPrice, Settings
from aicorp.models.events import EventType
from aicorp.models.handoffs import Review, ReviewComment, TaskHandoff, TestReport
from aicorp.models.org import SYSTEM, AgentSpec, OrgProposal, RoleProposal, TaskPlan
from aicorp.models.run import Run
from aicorp.observability.trace import trace_for_run
from aicorp.runtime import claude_code_builder as ccb
from aicorp.runtime import factory
from aicorp.runtime import tasks as tasks_mod
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.services import Services, build_services
from aicorp.tools.base import ToolContext

PLAN_MODEL = "claude-plan:claude-sonnet-5-5"


def _settings(tmp_path: Path) -> Settings:
    s = Settings(home=tmp_path / "home",
                 routing_ladders=[["t:low", "t:mid", "t:top"],
                                  ["claude-plan:claude-haiku-5-5", PLAN_MODEL,
                                   "claude-plan:claude-opus-5-5"]])
    for m in ("t:low", "t:mid", "t:top"):
        s.prices[m] = ModelPrice(input_per_mtok=1, output_per_mtok=1)
    s.ensure_dirs()
    return s


def _run(settings: Settings, *, builder_model: str = "fake:x"
         ) -> tuple[Services, str, AgentSpec, AgentSpec]:
    s = build_services(settings, llm=FakeLLM())
    run = s.store.create_run(Run(goal="g", template="code_company", company_budget_usd=20.0))
    s.workspaces.create(run.id)
    factory.mark(s, run.id, "medium")
    proposal = OrgProposal(
        roles=[RoleProposal(name="builder-1", role="builder", team="e", system_prompt="b",
                            tools=[], budget_usd=1.0)],
        spec="s", acceptance_criteria=["c"],
        tasks=[TaskPlan(title="one", spec="do one", acceptance_criteria=["ok"],
                        files=["a.py"])])
    s.store.approve_org(run.id, proposal, actor_id="owner")

    def agent(name: str, role: str, tools: list[str], model: str, to: str) -> AgentSpec:
        return s.store.add_agent(AgentSpec(
            run_id=run.id, name=name, role=role, team="e", parent_id=None, reports_to=to,
            system_prompt="x", tools=tools, model=model, budget_usd=5.0, depth=1),
            actor_id=SYSTEM)

    ceo = agent("ceo", "ceo", ["send_memo", "assign_task", "add_tasks", "answer_question"],
                "fake:x", "owner")
    b = agent("builder-1", "builder", ["write_file", "task_done", "ask_question"],
              builder_model, ceo.id)
    tasks_mod.add_proposal_tasks(s, run.id, proposal, actor_id=ceo.id, factory=True)
    factory.auto_assign(s, run.id)
    return s, run.id, ceo, b


def _call(s: Services, rid: str, agent: AgentSpec, name: str, args: dict) -> tuple[bool, str]:
    res = s.tools.execute(ToolContext(services=s, run_id=rid, agent=agent), name, args)
    return res.ok, res.output


def _handoffs(s: Services, rid: str, schema: str) -> list[dict[str, Any]]:
    return [e.payload for e in s.store.events.query(rid, types=[EventType.HANDOFF])
            if e.payload.get("schema") == schema]


def test_models_are_bounded() -> None:
    h = TaskHandoff(task_id="T1", summary="x" * 5000, files_changed=["f"] * 50)
    assert len(h.summary) == 2000 and len(h.files_changed) == 30
    r = Review(task_id="T1", specialty="security", approved=False,
               comments=[ReviewComment(severity="blocker", text="sql injection")])
    assert r.blockers() == ["sql injection"]
    assert TestReport(task_id="T1", passed=True, ran=["pytest: 0"]).could_not_run == []


def test_task_done_emits_typed_handoff(settings: Settings) -> None:
    s, rid, ceo, b = _run(settings)
    ok, out = _call(s, rid, b, "write_file", {"path": "a.py", "content": "x = 1\n"})
    assert ok, out
    ok, out = _call(s, rid, b, "task_done", {
        "task_id": "T1", "summary": "built a", "files_changed": ["a.py"],
        "tests_run": ["pytest -q: 3 passed"], "confidence": "high"})
    assert ok, out
    [h] = _handoffs(s, rid, "TaskHandoff")
    assert h["task_id"] == "T1" and h["from_id"] == b.id
    assert h["data"]["tests_run"] == ["pytest -q: 3 passed"] and h["data"]["confidence"] == "high"
    tester = h["to_id"]
    assert tester in ("tester", SYSTEM) or tester  # the tester seat when one exists


def test_old_task_done_call_still_works(settings: Settings) -> None:
    s, rid, _, b = _run(settings)
    ok, out = _call(s, rid, b, "task_done", {"task_id": "T1", "summary": "done"})
    assert ok, out
    assert _handoffs(s, rid, "TaskHandoff")[0]["data"]["confidence"] == "medium"


def test_parse_handoff_block() -> None:
    text = ('Built it.\nHANDOFF {"summary": "a", "files_changed": ["a.py"], '
            '"tests_run": ["pytest: ok"], "confidence": "low"}\nSTATUS: DONE')
    assert ccb.parse_handoff(text) == {"summary": "a", "files_changed": ["a.py"],
                                       "tests_run": ["pytest: ok"], "confidence": "low"}
    fenced = 'x\n```\nHANDOFF {"summary": "b"}\n```\nSTATUS: DONE'
    assert ccb.parse_handoff(fenced) == {"summary": "b"}
    assert ccb.parse_handoff("HANDOFF {not json}\nSTATUS: DONE") is None
    assert ccb.parse_handoff("STATUS: DONE") is None


class _Proc:
    def __init__(self, data: dict[str, Any]) -> None:
        self.stdout, self.stderr, self.returncode = json.dumps(data), "", 0


def _runner(result: str):  # noqa: ANN202
    def run(cmd, **kw):  # noqa: ANN001, ANN202, ARG001
        return _Proc({"result": result, "session_id": "s-1", "num_turns": 3,
                      "usage": {"input_tokens": 10, "output_tokens": 10}})
    return run


def test_claude_code_done_calls_task_done_in_factory(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_plan, "cli_path", lambda: "claude")
    s, rid, _, b = _run(_settings(tmp_path), builder_model=PLAN_MODEL)
    result = ('Done.\nHANDOFF {"summary": "built one", "files_changed": ["a.py"], '
              '"tests_run": ["pytest -q: 2 passed"], "confidence": "high"}\nSTATUS: DONE')
    ccb.run_builder_turn(s, rid, b, [], PLAN_MODEL, runner=_runner(result))
    [t] = tasks_mod.board(s, rid)
    assert t.status == "testing" and t.summary == "built one"
    [h] = _handoffs(s, rid, "TaskHandoff")
    assert h["data"]["tests_run"] == ["pytest -q: 2 passed"]


def test_bad_handoff_block_falls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_plan, "cli_path", lambda: "claude")
    s, rid, _, b = _run(_settings(tmp_path), builder_model=PLAN_MODEL)
    ccb.run_builder_turn(s, rid, b, [], PLAN_MODEL,
                         runner=_runner("All built and tested.\nSTATUS: DONE"))
    [t] = tasks_mod.board(s, rid)
    assert t.status == "testing"
    [h] = _handoffs(s, rid, "TaskHandoff")
    assert h["data"]["confidence"] == "medium" and "All built" in h["data"]["summary"]


def test_factory_rules_ask_for_handoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_plan, "cli_path", lambda: "claude")
    s, rid, _, b = _run(_settings(tmp_path), builder_model=PLAN_MODEL)
    seen: list[str] = []

    def run(cmd, **kw):  # noqa: ANN001, ANN202
        seen.append(kw.get("input", ""))
        return _Proc({"result": "STATUS: DONE", "session_id": "s", "num_turns": 1,
                      "usage": {}})
    ccb.run_builder_turn(s, rid, b, s.store.unread_memos(b.id), PLAN_MODEL, runner=run)
    assert "HANDOFF {" in seen[0] and "tests_run" in seen[0]


def test_trace_shows_handoff_edges(settings: Settings) -> None:
    s, rid, _, b = _run(settings)
    _call(s, rid, b, "task_done", {"task_id": "T1", "summary": "done"})
    t = trace_for_run(s.store, rid)
    edges = [e for e in t["edges"] if e["kind"] == "handoff" and e["reason"] == "TaskHandoff"]
    assert edges and edges[0]["from_agent"] == b.id


# -- Task 10: questions and uncertainty --

def test_ask_question_reaches_ceo_as_spec_gap(settings: Settings) -> None:
    s, rid, ceo, b = _run(settings)
    ok, out = _call(s, rid, b, "ask_question", {"task_id": "T1",
                                                "question": "Which date format?"})
    assert ok, out
    [h] = _handoffs(s, rid, "SpecGap")
    assert (h["from_id"], h["to_id"]) == (b.id, ceo.id)
    memo = s.store.unread_memos(ceo.id)[-1]
    assert memo.kind == "question" and "Which date format?" in memo.body
    assert "answer_question" in memo.body


def test_ask_question_only_for_own_task(settings: Settings) -> None:
    s, rid, ceo, b = _run(settings)
    ok, out = _call(s, rid, ceo, "ask_question", {"task_id": "T1", "question": "q"})
    assert not ok


def test_answer_with_update_spec_changes_task_spec(settings: Settings) -> None:
    s, rid, ceo, b = _run(settings)
    _call(s, rid, b, "ask_question", {"task_id": "T1", "question": "Which date format?"})
    ok, out = _call(s, rid, ceo, "answer_question", {
        "task_id": "T1", "answer": "Use ISO 8601.", "update_spec": True})
    assert ok, out
    t = tasks_mod.get_task(s, rid, "T1")
    assert t.spec.endswith("Use ISO 8601.")
    memo = s.store.unread_memos(b.id)[-1]
    assert memo.kind == "answer" and "Use ISO 8601." in memo.body


def test_answer_without_update_keeps_spec(settings: Settings) -> None:
    s, rid, ceo, b = _run(settings)
    ok, _ = _call(s, rid, ceo, "answer_question", {"task_id": "T1", "answer": "Fine."})
    assert ok and tasks_mod.get_task(s, rid, "T1").spec == "do one"


def test_claude_code_blocked_question(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_plan, "cli_path", lambda: "claude")
    s, rid, ceo, b = _run(_settings(tmp_path), builder_model=PLAN_MODEL)
    ccb.run_builder_turn(s, rid, b, [], PLAN_MODEL, runner=_runner(
        "I need one thing.\nQUESTION: Should dates be UTC?\nSTATUS: BLOCKED"))
    [h] = _handoffs(s, rid, "SpecGap")
    assert h["data"]["question"] == "Should dates be UTC?"
    assert tasks_mod.get_task(s, rid, "T1").status == "assigned"


def test_low_confidence_handoff_memos_ceo(settings: Settings) -> None:
    s, rid, ceo, b = _run(settings)
    ok, out = _call(s, rid, b, "task_done", {
        "task_id": "T1", "summary": "built", "confidence": "low",
        "assumptions": ["dates are UTC"]})
    assert ok, out
    memo = s.store.unread_memos(ceo.id)[-1]
    assert memo.kind == "question" and "dates are UTC" in memo.body
    assert tasks_mod.get_task(s, rid, "T1").status == "testing"


def test_factory_tools_include_questions() -> None:
    from aicorp.runtime import modes

    assert "ask_question" in modes.FACTORY_TOOLS["builder"]
    assert "ask_question" in modes.FACTORY_TOOLS["fixer"]
    assert "answer_question" in modes.FACTORY_TOOLS["ceo"]


def test_builder_prompt_has_lessons(settings: Settings) -> None:
    s, rid, _, b = _run(settings)
    hr_id = SYSTEM
    s.store.events.emit(rid, EventType.HANDBOOK_ENTRY, hr_id, payload={
        "lesson": "Run the linter before task_done.", "template": "code_company",
        "goal": "g", "status": "finished", "tags": ["g"], "audience": "builder"})
    prompt = ccb.build_prompt(s, rid, b, [], first=True)
    assert "Lessons from past projects" in prompt
    assert "Run the linter before task_done." in prompt
    later = ccb.build_prompt(s, rid, b, [], first=False)
    assert "Lessons from past projects" not in later
