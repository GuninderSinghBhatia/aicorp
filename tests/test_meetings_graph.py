"""Meetings (V3 S1) through the REAL graph: SQLite store, governance, LangGraph runtime and
checkpointer, with the scripted V1 todo demo company. Work modes (2026-12-04): meetings are
agents only, one round, and never wait for the owner.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from langchain_core.messages import AIMessage, BaseMessage

from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL, build_demo_llm
from aicorp.models.budget import Usage
from aicorp.models.events import Event, EventType
from aicorp.models.org import AgentSpec
from aicorp.runtime.company import Company, RunReport
from aicorp.runtime.fake_llm import FakeLLM, text
from aicorp.services import Services, build_services

OWNER_LINE = "Keep it to one file please"


def _ceo_at_meeting(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
    """Speaks normally; as the decision writer, quotes what the owner said."""
    prompt = "\n".join(str(m.content) for m in messages)
    if "closing a short strategy meeting" not in prompt:
        return text("We follow the approved plan.")
    owner = [ln.split(": ", 1)[1] for ln in prompt.splitlines() if "OWNER (the client):" in ln]
    return text("Decision: proceed." + (f" Owner asked: {owner[0]}" if owner else ""))


def _llm() -> FakeLLM:
    llm = build_demo_llm()
    llm.add("ceo@meeting", *([_ceo_at_meeting] * 30))
    return llm


def _boot(settings: Settings, triggers: Sequence[str], llm: FakeLLM | None = None,
          ) -> tuple[Services, Company, FakeLLM]:
    settings.meeting_triggers = list(triggers)
    llm = llm or _llm()
    services = build_services(settings, llm=llm)
    return services, Company(services), llm


def _events(s: Services, run_id: str, *types: EventType) -> list[Event]:
    return s.store.events.query(run_id, types=list(types) or None)


def _team_artifacts(s: Services, run_id: str) -> list[Event]:
    """artifact.written by the team: the independent tester writes its acceptance tests
    right after approval, which is not team work."""
    tester = {a.id for a in s.store.list_agents(run_id) if a.role == "tester"}
    return [e for e in _events(s, run_id, EventType.ARTIFACT_WRITTEN)
            if e.actor_id not in tester]


def _assert_no_duplicates(s: Services, run_id: str) -> None:
    started = Counter(e.payload["trigger"] for e in _events(s, run_id, EventType.MEETING_STARTED))
    assert all(n == 1 for n in started.values()), started
    msgs = Counter((e.payload["meeting_id"], e.actor_id, e.payload["round"])
                   for e in _events(s, run_id, EventType.MEETING_MESSAGE))
    assert all(n == 1 for n in msgs.values()), msgs
    asked = Counter((e.payload.get("meeting_id"), e.payload.get("round"))
                    for e in _events(s, run_id, EventType.HUMAN_INTERRUPT))
    assert all(n == 1 for n in asked.values()), asked
    replied = Counter((e.payload.get("meeting_id"), e.payload.get("round"))
                      for e in _events(s, run_id, EventType.HUMAN_REPLY))
    assert all(n == 1 for n in replied.values()), replied
    decided = Counter(e.payload["meeting_id"] for e in _events(s, run_id, EventType.MEETING_DECISION))
    assert all(n == 1 for n in decided.values()), decided


def _approve(company: Company) -> RunReport:
    started = company.start(DEMO_GOAL)
    return company.approve(started.run_id)


def test_kickoff_runs_before_work_and_decision_reaches_ceo(settings: Settings) -> None:
    services, company, llm = _boot(settings, ["after_planning"])
    report = _approve(company)
    run_id = report.run_id
    assert report.status == "finished", report.failure_reason
    assert report.pending is None and report.verdict is not None and report.verdict.passed
    [started] = _events(services, run_id, EventType.MEETING_STARTED)
    assert started.payload["max_rounds"] == 1
    assert started.payload["agenda"] == "Kickoff: confirm plan, risks, who does what"
    speakers = [e.payload["speaker"] for e in _events(services, run_id, EventType.MEETING_MESSAGE)]
    assert speakers == ["ceo", "planner", "builder", "fixer"]
    [decision] = _events(services, run_id, EventType.MEETING_DECISION)
    assert decision.payload["trigger"] == "after_planning"
    assert decision.payload["notes"]["decided"]
    ceo = next(a for a in services.store.list_agents(run_id) if a.role == "ceo")
    [memo] = [m for m in services.store.list_memos(run_id) if m.kind == "decision"]
    assert memo.from_id == "system" and memo.to_id == ceo.id
    assert memo.read_at is not None  # the CEO read it on its next turn
    # Decision before any team work; the owner was asked only to approve the org.
    assert decision.seq < _team_artifacts(services, run_id)[0].seq
    assert len(_events(services, run_id, EventType.HUMAN_INTERRUPT)) == 1
    _assert_no_duplicates(services, run_id)


def test_all_triggers_run_finishes(settings: Settings) -> None:
    services, company, _ = _boot(settings, ["after_planning", "first_build", "before_delivery"])
    report = _approve(company)
    assert report.status == "finished", report.failure_reason
    assert report.verdict is not None and report.verdict.passed
    run_id = report.run_id
    evs = _events(services, run_id)
    types = [e.type for e in evs]
    decisions = [e for e in evs if e.type == EventType.MEETING_DECISION]
    assert [d.payload["trigger"] for d in decisions] == [
        "after_planning", "first_build", "before_delivery"]
    first_ok = next(i for i, e in enumerate(evs) if e.type == EventType.TOOL_CALL
                    and e.payload.get("tool") == "run_tests")
    starts = {e.payload["trigger"]: i for i, e in enumerate(evs)
              if e.type == EventType.MEETING_STARTED}
    assert starts["first_build"] > first_ok
    assert types.index(EventType.RUN_DONE_DECLARED) < starts["before_delivery"]
    assert starts["before_delivery"] < types.index(EventType.TEST_STARTED)
    assert not [e for e in evs if e.type == EventType.HUMAN_REPLY
                and e.payload.get("kind") == "meeting"]
    assert sum(m.kind == "decision" for m in services.store.list_memos(run_id)) == 3
    _assert_no_duplicates(services, run_id)


def test_kill_during_meeting_halts(settings: Settings) -> None:
    holder: dict[str, Services] = {}

    def kill_then_speak(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
        s = holder["s"]
        run_id = s.store.list_runs()[0].id
        s.killswitch.engage(run_id, reason="owner pressed kill")
        return text("Plan is fine.")

    llm = _llm()
    llm.scripts["ceo@meeting"] = [kill_then_speak]
    services, company, llm = _boot(settings, ["after_planning"], llm=llm)
    holder["s"] = services
    report = _approve(company)
    assert report.status == "halted" and report.failure_reason == "killswitch"
    assert not _events(services, report.run_id, EventType.MEETING_DECISION)
    assert not _team_artifacts(services, report.run_id)


class _BigBill(FakeLLM):
    """Bills one huge call for `name` (blowing the company cap) on its `nth` call."""

    def __init__(self, base: FakeLLM, name: str, nth: int) -> None:
        super().__init__(base.scripts, usage=base.usage, model=base.model)
        self.name, self.nth, self.seen = name, nth, 0

    def call(self, agent, messages, tools):  # type: ignore[no-untyped-def]
        resp = super().call(agent, messages, tools)
        if agent.name == self.name:
            self.seen += 1
            if self.seen == self.nth:
                return resp.model_copy(update={"usage": Usage(tokens_in=10_000_000,
                                                              tokens_out=0)})
        return resp


def test_company_budget_exhausted_mid_meeting_ends_run(settings: Settings) -> None:
    llm = _BigBill(_llm(), "planner@meeting", nth=1)  # round 1, second speaker
    services, company, _ = _boot(settings, ["after_planning"], llm=llm)
    after = _approve(company)
    assert after.status in ("failed", "halted")
    assert after.failure_reason == "company_budget_exceeded"
    assert after.pending is None
    run_id = after.run_id
    spoke = [e.payload["speaker"] for e in _events(services, run_id, EventType.MEETING_MESSAGE)]
    assert spoke == ["ceo", "planner"]  # builder never spoke
    assert not _events(services, run_id, EventType.MEETING_DECISION)
    assert services.ledger.company_spent(run_id) >= after.cap_usd


def test_agent_without_budget_is_noted_and_meeting_goes_on(settings: Settings) -> None:
    holder: dict[str, Services] = {}

    def broke_planner(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
        s = holder["s"]
        run_id = s.store.list_runs()[0].id
        planner = s.store.get_agent_by_name(run_id, "planner")
        assert planner is not None
        s.store.set_agent_budget(planner.id, 0.0, actor_id="system", reason="test")
        return text("Plan is fine.")

    llm = _llm()
    llm.scripts["ceo@meeting"] = [broke_planner, *llm.scripts["ceo@meeting"]]
    services, company, _ = _boot(settings, ["after_planning"], llm=llm)
    holder["s"] = services
    report = _approve(company)
    said = {e.payload["speaker"]: e.payload["text"]
            for e in _events(services, report.run_id, EventType.MEETING_MESSAGE)}
    assert said["planner"] == "(no budget to speak)"
    assert said["builder"] != "(no budget to speak)"
    assert _events(services, report.run_id, EventType.MEETING_DECISION)
    _assert_no_duplicates(services, report.run_id)


def test_meetings_off_means_no_meeting_events(settings: Settings) -> None:
    services, company, _ = _boot(settings, [])
    started = company.start(DEMO_GOAL)
    report = company.approve(started.run_id)
    assert report.status == "finished" and report.pending is None
    assert not _events(services, report.run_id, EventType.MEETING_STARTED)
