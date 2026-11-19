"""V5 review fix: a pricier fallback model cannot overshoot the agent budget or the
company cap, and a kill between the primary failure and the fallback stops the fallback."""

from __future__ import annotations

from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from aicorp.config import ModelPrice, Settings
from aicorp.errors import Halted, TurnAborted
from aicorp.models.budget import Usage
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run
from aicorp.runtime.llm import FallbackLLM, LLMResponse, governed_call
from aicorp.services import build_services


class _Primary:
    def __init__(self) -> None:
        self.models: list[str] = []

    def call(self, agent, messages, tools):  # noqa: ANN001, ANN201
        self.models.append(agent.model)
        if agent.model == "cheap":
            raise RuntimeError("down")
        return LLMResponse(message=AIMessage(content="hi"),
                           usage=Usage(tokens_in=1000, tokens_out=1000), model=agent.model)


def _setup(tmp_path: Path, cap: float = 0.05):  # noqa: ANN202
    s = Settings(home=tmp_path / "home")
    s.prices["cheap"] = ModelPrice(input_per_mtok=1, output_per_mtok=1)
    s.prices["pricey"] = ModelPrice(input_per_mtok=1000, output_per_mtok=1000)
    s.max_tokens_per_call = 1000
    primary = _Primary()
    svc = build_services(s, llm=FallbackLLM(primary, "pricey"))
    run = svc.store.create_run(Run(goal="g", template="code_company", company_budget_usd=cap))
    agent = svc.store.add_agent(AgentSpec(
        run_id=run.id, name="b", role="builder", team="t", parent_id=None, reports_to="owner",
        system_prompt="", tools=[], model="cheap", budget_usd=cap, depth=1), actor_id="owner")
    return svc, run, agent, primary


def test_pricey_fallback_is_reserved_and_refused_past_the_cap(tmp_path: Path) -> None:
    svc, run, agent, primary = _setup(tmp_path)
    with pytest.raises((Halted, TurnAborted)):
        governed_call(svc, agent, [HumanMessage(content="x")], [])
    assert primary.models == []  # refused before any provider call
    assert svc.ledger.company_spent(run.id) <= run.company_budget_usd


def test_fallback_within_budget_is_charged_at_its_price(tmp_path: Path) -> None:
    svc, run, agent, primary = _setup(tmp_path, cap=10.0)
    resp = governed_call(svc, agent, [HumanMessage(content="x")], [])
    assert resp.model == "pricey" and resp.fallback_from == "cheap"
    assert primary.models == ["cheap", "pricey"]
    assert svc.ledger.company_spent(run.id) == pytest.approx(2.0)


def test_kill_before_fallback_stops_it(tmp_path: Path) -> None:
    svc, run, agent, primary = _setup(tmp_path, cap=10.0)

    class _KillThenFail(_Primary):
        def call(self, a, messages, tools):  # noqa: ANN001, ANN201
            if a.model == "cheap":
                svc.killswitch.engage(run.id, actor_id="owner", reason="test")
            return super().call(a, messages, tools)

    fb = svc.llm
    assert isinstance(fb, FallbackLLM)
    fb.primary = _KillThenFail()
    with pytest.raises(Halted):
        governed_call(svc, agent, [HumanMessage(content="x")], [])
    assert fb.primary.models == ["cheap"]  # the fallback never ran
    assert svc.ledger.company_spent(run.id) == 0
