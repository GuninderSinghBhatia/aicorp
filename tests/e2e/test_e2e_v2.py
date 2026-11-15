"""V2 end-to-end: the V2 demo company ("Build a URL shortener API with tests") on REAL
components (SQLite store, governance incl. hiring and HR, LangGraph runtime, roles, tools,
workspace) with the scripted demo LLM. Part D V2 demo.

These need the Hiring (S1) and HR (S2) streams merged; with Phase 0 stubs the hire fails
(NotImplementedError) and no freeze happens, so they fail until then.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from aicorp.config import Settings
from aicorp.demo.v2_script import (
    FREEZE_DEMO_BUDGET_USD,
    INTERN2_NAME,
    INTERN_BUDGET_USD,
    INTERN_NAME,
    V2_DEMO_GOAL,
    build_v2_demo_llm,
)
from aicorp.models.budget import Usage
from aicorp.models.events import Event, EventType
from aicorp.models.org import AgentSpec
from aicorp.runtime.company import Company
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.runtime.llm import LLMResponse
from aicorp.services import Services, build_services


def _boot(settings: Settings, llm: FakeLLM) -> tuple[Services, Company]:
    services = build_services(settings, llm=llm)
    return services, Company(services)


def _ids(services: Services, run_id: str) -> dict[str, str]:
    return {a.name: a.id for a in services.store.list_agents(run_id)}


def _events(services: Services, run_id: str, t: EventType) -> list[Event]:
    return services.store.events.query(run_id, types=[t])


# ---- the demo ---------------------------------------------------------------------------


def test_v2_demo_end_to_end(settings: Settings) -> None:
    services, company = _boot(settings, build_v2_demo_llm())
    started = company.start(V2_DEMO_GOAL)
    assert started.awaiting_approval and started.proposal is not None
    builder_seat = next(r for r in started.proposal.roles if r.name == "builder")
    assert builder_seat.can_hire and builder_seat.max_children == 2
    report = company.approve(started.run_id)
    run_id = report.run_id
    assert report.status == "finished", report.failure_reason
    assert report.verdict is not None and report.verdict.passed and report.verdict.exit_code == 0
    ids = _ids(services, run_id)

    # spec gap: builder -> planner, answered in the same thread
    sent = _events(services, run_id, EventType.MEMO_SENT)
    [gap] = [e for e in sent if e.payload["kind"] == "spec_gap"]
    assert gap.actor_id == ids["builder"] and gap.target_id == ids["planner"]
    assert gap.payload["requires_response"] is True
    [answer] = [e for e in sent if e.payload["kind"] == "answer"]
    assert answer.actor_id == ids["planner"] and answer.target_id == ids["builder"]
    assert answer.payload["thread_id"] == gap.payload["thread_id"]
    assert (answer.seq or 0) > (gap.seq or 0)

    # the builder hired intern1 (depth 2) with a budget carved from its own
    hired = [e for e in _events(services, run_id, EventType.AGENT_HIRED)
             if e.payload["name"] == INTERN_NAME]
    assert len(hired) == 1
    assert hired[0].payload["parent_id"] == ids["builder"] and hired[0].payload["depth"] == 2
    assert hired[0].payload["budget_usd"] == pytest.approx(INTERN_BUDGET_USD)
    carve = [e for e in _events(services, run_id, EventType.BUDGET_ALLOCATED)
             if e.target_id == ids["builder"]]
    assert carve and carve[0].payload["old"] - carve[0].payload["new"] == pytest.approx(INTERN_BUDGET_USD)
    intern: AgentSpec = services.store.get_agent(ids[INTERN_NAME])
    assert intern.role == "intern" and intern.parent_id == ids["builder"]
    assert set(intern.tools) <= set(services.store.get_agent(ids["builder"]).tools)

    # the intern wrote the tests and reported to the builder
    written = [e for e in _events(services, run_id, EventType.ARTIFACT_WRITTEN)
               if e.actor_id == ids[INTERN_NAME]]
    assert [e.payload["path"] for e in written] == ["test_shortener.py"]
    assert any(e.actor_id == ids[INTERN_NAME] and e.target_id == ids["builder"]
               and e.payload["kind"] == "status" for e in sent)
    ws = Path(report.workspace)
    assert (ws / "shortener.py").is_file() and (ws / "test_shortener.py").is_file()

    # far from 80% of the cap: no freeze
    assert not _events(services, run_id, EventType.FREEZE_ON)
    company.close()


# ---- HR freezes hiring past 80% ---------------------------------------------------------


class _BigPlannerCallLLM(FakeLLM):
    """V2 demo LLM whose planner call right after it answered the spec gap bills `big`, so
    company spend passes 80% of the cap before the builder tries to hire."""

    def __init__(self, base: FakeLLM, big: Usage) -> None:
        super().__init__(base.scripts, usage=base.usage, model=base.model)
        self.big, self.used_big = big, False

    def call(self, agent: AgentSpec, messages: Sequence[BaseMessage],
             tools: Sequence[dict]) -> LLMResponse:  # type: ignore[type-arg]
        resp = super().call(agent, messages, tools)
        if agent.name == "planner" and not self.used_big and _answered(messages):
            self.used_big = True
            return resp.model_copy(update={"usage": self.big})
        return resp


def _answered(messages: Sequence[BaseMessage]) -> bool:
    return isinstance(messages[-1], ToolMessage) and any(
        isinstance(m, AIMessage) and any(
            tc["name"] == "send_memo" and tc["args"].get("kind") == "answer"
            for tc in m.tool_calls)
        for m in messages)


def test_hr_freezes_hiring_past_80_percent(settings: Settings) -> None:
    cap = 0.5
    big = Usage(tokens_in=int(0.84 * cap * 1_000_000), tokens_out=0)  # $0.42 at fake prices
    llm = _BigPlannerCallLLM(build_v2_demo_llm(), big)
    services, company = _boot(settings, llm)
    started = company.start(V2_DEMO_GOAL, budget_usd=cap)
    report = company.approve(started.run_id)
    run_id = report.run_id
    assert llm.used_big

    events = services.store.events.query(run_id)
    freezes = [e for e in events if e.type == EventType.FREEZE_ON]
    assert len(freezes) == 1
    spent_before = sum(e.cost_usd for e in events
                       if e.type == EventType.BUDGET_CHARGED and (e.seq or 0) < (freezes[0].seq or 0))
    assert spent_before >= settings.freeze_on_fraction * cap

    # the builder's later hire is denied because of the freeze; nobody was hired
    denied = [e for e in events if e.type == EventType.TOOL_DENIED and e.payload["tool"] == "hire"]
    assert denied and (denied[0].seq or 0) > (freezes[0].seq or 0)
    assert "freeze" in denied[0].payload["reason"].lower()  # HireDenied("hiring_freeze")
    assert services.store.get_agent_by_name(run_id, INTERN_NAME) is None
    assert services.store.run_spent(run_id) <= cap
    company.close()


# ---- one run: spec gap -> answer -> hire -> 80% -> freeze -> denied hire -> pass --------


def test_v2_demo_gap_hire_freeze_one_run(settings: Settings) -> None:
    """The whole V2 demo in ONE scripted run, on real components, with the documented
    demo cap (FREEZE_DEMO_BUDGET_USD, the value `aicorp run ... --demo shortener --budget`
    uses)."""
    cap = FREEZE_DEMO_BUDGET_USD
    services, company = _boot(settings, build_v2_demo_llm())
    started = company.start(V2_DEMO_GOAL, budget_usd=cap)
    report = company.approve(started.run_id)
    run_id = report.run_id
    assert report.status == "finished", report.failure_reason
    assert report.verdict is not None and report.verdict.passed and report.verdict.exit_code == 0
    ids = _ids(services, run_id)
    events = services.store.events.query(run_id)

    def seq(e: Event) -> int:
        return e.seq or 0

    sent = [e for e in events if e.type == EventType.MEMO_SENT]
    [gap] = [e for e in sent if e.payload["kind"] == "spec_gap"]
    [answer] = [e for e in sent if e.payload["kind"] == "answer"]
    assert (gap.actor_id, gap.target_id) == (ids["builder"], ids["planner"])
    assert answer.payload["thread_id"] == gap.payload["thread_id"]

    [hire1] = [e for e in events if e.type == EventType.AGENT_HIRED
               and e.payload["name"] == INTERN_NAME]
    assert hire1.actor_id == ids["builder"] and hire1.payload["depth"] == 2

    [freeze] = [e for e in events if e.type == EventType.FREEZE_ON]
    spent_at_freeze = sum(e.cost_usd for e in events
                          if e.type == EventType.BUDGET_CHARGED and seq(e) < seq(freeze))
    spent_at_hire1 = sum(e.cost_usd for e in events
                         if e.type == EventType.BUDGET_CHARGED and seq(e) < seq(hire1))
    assert spent_at_hire1 < settings.freeze_on_fraction * cap <= spent_at_freeze

    denied = [e for e in events if e.type == EventType.TOOL_DENIED
              and e.payload["tool"] == "hire"]
    assert len(denied) == 1 and denied[0].actor_id == ids["builder"]
    assert INTERN2_NAME in denied[0].payload["args"]
    assert "hiring_freeze" in denied[0].payload["reason"]
    assert services.store.get_agent_by_name(run_id, INTERN2_NAME) is None

    # order: gap < answer < hire intern1 < freeze.on < denied intern2 < verdict
    [verdict] = [e for e in events if e.type == EventType.TEST_VERDICT]
    assert (seq(gap) < seq(answer) < seq(hire1) < seq(freeze) < seq(denied[0])
            < seq(verdict))
    assert services.store.run_spent(run_id) <= cap
    company.close()


def test_v2_demo_default_cap_hires_intern2_instead(settings: Settings) -> None:
    services, company = _boot(settings, build_v2_demo_llm())
    report = company.approve(company.start(V2_DEMO_GOAL).run_id)
    assert report.status == "finished", report.failure_reason
    run_id = report.run_id
    hired = {e.payload["name"] for e in _events(services, run_id, EventType.AGENT_HIRED)}
    assert {INTERN_NAME, INTERN2_NAME} <= hired
    assert not _events(services, run_id, EventType.FREEZE_ON)
    assert (Path(report.workspace) / "README.md").is_file()
    company.close()
