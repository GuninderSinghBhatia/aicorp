"""Dynamic routing (docs/superpowers/specs/2026-12-03-dynamic-routing-design.md): a rules
rater, an optional RouteLLM signal, and a router that moves a turn at most one rung on a
model ladder, priced into the budget reservation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from aicorp.config import ModelPrice, Settings, apply_model_choices, load_model_choices
from aicorp.models.budget import Usage
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run
from aicorp.runtime import router, routellm_signal
from aicorp.runtime.llm import LLMResponse, governed_call
from aicorp.runtime.router import RouteSignals
from aicorp.services import build_services

LADDER = ["t:low", "t:mid", "t:top"]


class _Echo:
    """Answers with the model it was asked for and records it."""

    def __init__(self) -> None:
        self.models: list[str] = []

    def call(self, agent, messages, tools):  # noqa: ANN001, ANN201
        self.models.append(agent.model)
        return LLMResponse(message=AIMessage(content="ok"),
                           usage=Usage(tokens_in=100, tokens_out=100), model=agent.model)


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    s = Settings(home=tmp_path / "home", routing_ladders=[LADDER], meeting_triggers=[], **kw)
    s.prices["t:low"] = ModelPrice(input_per_mtok=1, output_per_mtok=1)
    s.prices["t:mid"] = ModelPrice(input_per_mtok=10, output_per_mtok=10)
    s.prices["t:top"] = ModelPrice(input_per_mtok=100, output_per_mtok=100)
    s.max_tokens_per_call = 1000
    s.ensure_dirs()
    return s


def _setup(tmp_path: Path, *, model: str = "t:mid", role: str = "builder",
           budget: float = 10.0, cap: float = 10.0, **kw: Any):  # noqa: ANN202
    s = _settings(tmp_path, **kw)
    llm = _Echo()
    svc = build_services(s, llm=llm)
    run = svc.store.create_run(Run(goal="g", template="code_company", company_budget_usd=cap))
    agent = svc.store.add_agent(AgentSpec(
        run_id=run.id, name="a", role=role, team="t", parent_id=None, reports_to="owner",
        system_prompt="", tools=[], model=model, budget_usd=budget, depth=1),
        actor_id="owner")
    return svc, run, agent, llm


# ---- rate ----------------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "want"), [
    ("ceo_plan", "hard"), ("tester_prepare", "hard"), ("tester_review", "hard"),
    ("meeting", "medium"), ("hr_report", "simple"), ("handbook", "simple"),
    ("something_new", "medium"),
])
def test_call_site_kind_sets_the_rating(kind: str, want: str) -> None:
    assert router.rate(RouteSignals(kind=kind, role="builder", est_tokens_in=50_000,
                                    n_tools=5))[0] == want


@pytest.mark.parametrize(("role", "want"), [
    ("planner", "hard"), ("Architect", "hard"), ("fixer", "hard"), ("debugger", "hard"),
    ("builder", "medium"), ("copywriter", "medium"),
])
def test_agent_turn_rating_by_role(role: str, want: str) -> None:
    assert router.rate(RouteSignals(role=role, est_tokens_in=5000, n_tools=3))[0] == want


def test_trouble_in_the_inbox_makes_a_turn_hard() -> None:
    d, reason, _ = router.rate(RouteSignals(role="builder", est_tokens_in=500, trouble=True))
    assert d == "hard" and "failure" in reason


def test_small_prompt_without_tools_is_simple() -> None:
    assert router.rate(RouteSignals(role="builder", est_tokens_in=500, n_tools=0))[0] == "simple"
    assert router.rate(RouteSignals(role="builder", est_tokens_in=500, n_tools=2))[0] == "medium"


def test_learned_score_refines_only_a_role_based_rating() -> None:
    sig = RouteSignals(role="builder", est_tokens_in=5000, n_tools=3, brief="x")
    assert router.rate(sig, learned=0.9)[:1] == ("hard",)
    assert router.rate(sig, learned=0.1)[:1] == ("simple",)
    assert router.rate(sig, learned=0.5)[:1] == ("medium",)
    # A turn fact and a fixed kind keep their rule rating.
    assert router.rate(RouteSignals(role="builder", trouble=True), learned=0.0)[0] == "hard"
    assert router.rate(RouteSignals(kind="hr_report"), learned=1.0)[0] == "simple"


# ---- route ---------------------------------------------------------------------------


def _route(svc, agent, **sig: Any):  # noqa: ANN001, ANN202
    return router.route(svc, agent, RouteSignals(role=agent.role, **sig))


def test_hard_steps_up_one_rung_simple_down_one(tmp_path: Path) -> None:
    svc, _, agent, _ = _setup(tmp_path)
    assert _route(svc, agent, trouble=True).model == "t:top"
    assert _route(svc, agent, est_tokens_in=10).model == "t:low"
    assert _route(svc, agent, est_tokens_in=5000, n_tools=2).model == "t:mid"


def test_never_more_than_one_rung_and_clamped(tmp_path: Path) -> None:
    svc, _, agent, _ = _setup(tmp_path, model="t:low")
    assert _route(svc, agent, trouble=True).model == "t:mid"  # not t:top
    svc, _, agent, _ = _setup(tmp_path / "b", model="t:top")
    d = _route(svc, agent, trouble=True)
    assert d.model == "t:top" and d.difficulty == "hard"


def test_lock_and_off_and_unknown_model_keep_the_agents_model(tmp_path: Path) -> None:
    svc, _, agent, _ = _setup(tmp_path, routing_locked_roles=["builder"])
    d = _route(svc, agent, trouble=True)
    assert d.model == "t:mid" and d.locked
    svc, _, agent, _ = _setup(tmp_path / "b", routing_enabled=False)
    assert _route(svc, agent, trouble=True).model == "t:mid"
    svc, _, agent, _ = _setup(tmp_path / "c", model="other:model")
    assert _route(svc, agent, trouble=True).model == "other:model"


def test_locking_default_locks_roles_without_their_own_model(tmp_path: Path) -> None:
    svc, _, agent, _ = _setup(tmp_path, routing_locked_roles=["default"])
    assert _route(svc, agent, trouble=True).locked  # builder has no model of its own
    svc, _, agent, _ = _setup(tmp_path / "b", role="ceo", routing_locked_roles=["default"])
    assert not _route(svc, agent, trouble=True).locked  # ceo has its own model


def test_low_budget_never_steps_up_and_medium_steps_down(tmp_path: Path) -> None:
    svc, run, agent, _ = _setup(tmp_path, budget=1.0)
    svc.ledger.charge(run.id, agent.id, "t:low", Usage(tokens_in=900_000, tokens_out=0))
    assert _route(svc, agent, trouble=True).model == "t:mid"
    d = _route(svc, agent, est_tokens_in=5000, n_tools=2)
    assert d.model == "t:low" and "budget" in d.reason


# ---- governed_call -------------------------------------------------------------------


def test_governed_call_calls_and_charges_the_routed_model(tmp_path: Path) -> None:
    svc, run, agent, llm = _setup(tmp_path, role="planner")  # planner -> hard -> t:top
    governed_call(svc, agent, [HumanMessage(content="x" * 9000)], [])
    assert llm.models == ["t:top"]
    assert svc.ledger.company_spent(run.id) == pytest.approx(0.02)  # 200 tok at $100/M
    ev = svc.store.events.query(run.id, types=[EventType.LLM_CALL])[-1]
    assert ev.payload["model"] == "t:top" and ev.payload["routed_from"] == "t:mid"
    assert ev.payload["difficulty"] == "hard" and ev.payload["route_reason"]


def test_step_up_that_does_not_fit_stays_on_the_agents_model(tmp_path: Path) -> None:
    # Worst case at t:top: (3000 in + 1000 out) * $100/M = $0.40 > the $0.30 budget,
    # while t:mid ($0.04) fits. The turn must not be aborted.
    svc, run, agent, llm = _setup(tmp_path, role="planner", budget=0.3, cap=10.0)
    governed_call(svc, agent, [HumanMessage(content="x" * 9000)], [])
    assert llm.models == ["t:mid"]
    ev = svc.store.events.query(run.id, types=[EventType.LLM_CALL])[-1]
    assert "routed_from" not in ev.payload and "budget" in ev.payload["route_reason"]


def test_kind_is_passed_by_single_call_sites(tmp_path: Path) -> None:
    svc, _, agent, llm = _setup(tmp_path, role="hr")
    governed_call(svc, agent, [HumanMessage(content="x" * 9000)], [], kind="hr_report")
    assert llm.models == ["t:low"]


def test_fake_model_runs_are_unchanged(settings: Settings) -> None:
    svc = build_services(settings, llm=_Echo())
    run = svc.store.create_run(Run(goal="g", template="code_company", company_budget_usd=1))
    agent = svc.store.add_agent(AgentSpec(
        run_id=run.id, name="a", role="planner", team="t", parent_id=None,
        reports_to="owner", system_prompt="", tools=[], model=settings.model_for_role("x"),
        budget_usd=1, depth=1), actor_id="owner")
    governed_call(svc, agent, [HumanMessage(content="hi")], [])
    ev = svc.store.events.query(run.id, types=[EventType.LLM_CALL])[-1]
    assert not {"routed_from", "difficulty", "route_reason"} & set(ev.payload)


# ---- one turn, one model -------------------------------------------------------------


def test_trouble_memo_is_detected() -> None:
    def memo(kind: str, subject: str, body: str = "") -> Memo:
        return Memo(run_id="r", kind=kind, from_id="x", to_id="y", subject=subject, body=body)

    assert router.inbox_has_trouble([memo("review", "Build rejected")])
    assert router.inbox_has_trouble([memo("status", "tests", "3 tests failed")])
    assert router.inbox_has_trouble([memo("task", "Fix the bug in parser")])
    assert not router.inbox_has_trouble([memo("task", "Write the README")])


def test_turn_decision_scores_the_brief_not_a_tool_result(tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    svc, _, agent, _ = _setup(tmp_path, routing_learned="bert")
    seen: list[str] = []

    def fake_score(settings: Settings, text: str) -> float:
        seen.append(text)
        return 0.95

    monkeypatch.setattr(routellm_signal, "strong_win_rate", fake_score)
    msgs = [SystemMessage(content="sys"), HumanMessage(content="BRIEF " + "y" * 9000)]
    d = router.route_turn(svc, agent, [], msgs, [{"type": "function"}])
    assert seen and seen[0].startswith("BRIEF") and len(seen[0]) <= 2000
    assert d.model == "t:top" and d.learned_score == pytest.approx(0.95)


# ---- the learned signal --------------------------------------------------------------


def test_learned_signal_is_off_by_default_and_never_raises(tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(tmp_path)
    assert routellm_signal.strong_win_rate(s, "x") is None  # off: nothing loaded
    s.routing_learned = "bert"
    monkeypatch.setattr(routellm_signal, "_load_bert", lambda: None)  # not installed
    routellm_signal._reset()
    assert routellm_signal.strong_win_rate(s, "x") is None

    class _Broken:
        def calculate_strong_win_rate(self, prompt: str) -> float:
            raise RuntimeError("boom")

    monkeypatch.setattr(routellm_signal, "_load_bert", lambda: _Broken())
    routellm_signal._reset()
    assert routellm_signal.strong_win_rate(s, "x") is None


def test_learned_signal_clamps_the_score(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(tmp_path, routing_learned="bert")

    class _Scorer:
        def calculate_strong_win_rate(self, prompt: str) -> float:
            return 1.7

    monkeypatch.setattr(routellm_signal, "_load_bert", lambda: _Scorer())
    routellm_signal._reset()
    assert routellm_signal.strong_win_rate(s, "x") == 1.0


# ---- settings ------------------------------------------------------------------------


def test_default_ladders_cover_api_and_plan_claude(tmp_path: Path) -> None:
    s = Settings(home=tmp_path)
    assert ["claude-plan:claude-haiku-5-5", "claude-plan:claude-sonnet-5-5",
            "claude-plan:claude-opus-5-5"] in s.routing_ladders
    assert ["anthropic:claude-haiku-5-5", "anthropic:claude-sonnet-5-5",
            "anthropic:claude-opus-5-5"] in s.routing_ladders
    assert s.routing_enabled and s.routing_learned == "llm"


def test_models_json_carries_lock_and_switch(tmp_path: Path) -> None:
    (tmp_path / "models.json").write_text(
        '{"locked_roles": ["ceo"], "routing_enabled": false}', encoding="utf-8")
    s = Settings(home=tmp_path)
    apply_model_choices(s, load_model_choices(tmp_path))
    assert s.routing_locked_roles == ["ceo"] and s.routing_enabled is False


def test_account_api_saves_lock_and_switch(tmp_path: Path) -> None:
    from aicorp import account

    s = Settings(home=tmp_path)
    account.set_models(s, None, None, locked_roles=["ceo", "tester"], routing_enabled=False)
    assert s.routing_locked_roles == ["ceo", "tester"] and s.routing_enabled is False
    again = Settings(home=tmp_path)
    apply_model_choices(again, load_model_choices(tmp_path))
    assert again.routing_locked_roles == ["ceo", "tester"] and not again.routing_enabled
    out = account.describe(s, fake=True)
    assert out["locked_roles"] == ["ceo", "tester"] and out["routing_enabled"] is False
    with pytest.raises(ValueError):
        account.set_models(s, None, None, locked_roles=["janitor"])


def test_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AICORP_HOME", str(tmp_path))
    monkeypatch.setenv("AICORP_ROUTING", "0")
    monkeypatch.setenv("AICORP_ROUTING_LEARNED", "bert")
    monkeypatch.setenv("AICORP_ROUTING_LADDERS", '[["a:1", "a:2"]]')
    s = Settings.from_env()
    assert not s.routing_enabled and s.routing_learned == "bert"
    assert s.routing_ladders == [["a:1", "a:2"]]
