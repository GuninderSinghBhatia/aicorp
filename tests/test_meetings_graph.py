"""Meetings (V3 S1) through the REAL graph: SQLite store, governance, LangGraph runtime and
checkpointer, with the scripted V1 todo demo company. The owner's seat is an interrupt
that Company.respond answers; meeting_node re-runs from the top on every resume.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

import pytest
from langchain_core.messages import AIMessage, BaseMessage

from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL, build_demo_llm
from aicorp.errors import AicorpError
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


def _to_meeting(company: Company) -> RunReport:
    started = company.start(DEMO_GOAL)
    report = company.approve(started.run_id)
    assert report.pending is not None and report.pending["kind"] == "meeting", report
    return report


def test_owner_speaks_rounds_advance_decision_reaches_ceo(settings: Settings) -> None:
    services, company, llm = _boot(settings, ["after_planning"])
    r1 = _to_meeting(company)
    run_id = r1.run_id
    p1 = r1.pending
    assert p1 is not None
    assert (p1["trigger"], p1["round"], p1["max_rounds"]) == ("after_planning", 1, 2)
    assert p1["agenda"] == "Kickoff: confirm plan, risks, who does what"
    assert [t["speaker"] for t in p1["transcript"]] == ["ceo", "planner", "builder", "fixer"]
    assert r1.status == "running"
    # Nobody did any work yet: the meeting comes before the first superstep.
    assert not _team_artifacts(services, run_id)

    # Answer from a brand-new Company (as `aicorp say` in another process would).
    company2 = Company(build_services(settings, llm=llm))
    r2 = company2.respond(run_id, {"say": OWNER_LINE})
    p2 = r2.pending
    assert p2 is not None and p2["round"] == 2 and p2["meeting_id"] == p1["meeting_id"]
    lines = [(t["speaker"], t["round"], t["text"]) for t in p2["transcript"]]
    assert ("owner", 1, OWNER_LINE) in lines
    assert len(lines) == 4 + 1 + 4
    # Round-2 speakers saw the owner's words.
    round2 = [c for c in llm.calls if c[0].endswith("@meeting")][4:]
    assert all(OWNER_LINE in "\n".join(str(m.content) for m in msgs) for _, msgs, _ in round2)

    r3 = company2.respond(run_id, {"skip": True})
    assert r3.status == "finished", r3.failure_reason
    assert r3.pending is None and r3.verdict is not None and r3.verdict.passed

    [decision] = _events(services, run_id, EventType.MEETING_DECISION)
    assert decision.payload["trigger"] == "after_planning"
    assert OWNER_LINE in decision.payload["decision"]
    assert decision.payload["owner_input"] == [OWNER_LINE]
    ceo = next(a for a in services.store.list_agents(run_id) if a.role == "ceo")
    [memo] = [m for m in services.store.list_memos(run_id) if m.kind == "decision"]
    assert memo.from_id == "system" and memo.to_id == ceo.id and OWNER_LINE in memo.body
    assert memo.read_at is not None  # the CEO read it on its next turn
    first_ceo_turn = next(msgs for name, msgs, _ in llm.calls
                          if name == "ceo" and any("Meeting decision" in str(m.content)
                                                   for m in msgs))
    assert first_ceo_turn
    # Event order: decision before any team work, which comes before the verdict.
    [decision] = _events(services, run_id, EventType.MEETING_DECISION)
    assert decision.seq < _team_artifacts(services, run_id)[0].seq
    assert len(_events(services, run_id, EventType.HUMAN_INTERRUPT)) == 3  # org + 2 seats
    _assert_no_duplicates(services, run_id)


def test_all_triggers_skipped_run_finishes(settings: Settings) -> None:
    services, company, _ = _boot(settings, ["after_planning", "first_build", "before_delivery"])
    report = _to_meeting(company)
    seats = []
    while report.pending is not None:
        seats.append((report.pending["trigger"], report.pending["round"]))
        report = company.respond(report.run_id, {"skip": True})
    assert report.status == "finished", report.failure_reason
    assert report.verdict is not None and report.verdict.passed
    assert seats == [(t, r) for t in ("after_planning", "first_build", "before_delivery")
                     for r in (1, 2)]
    run_id = report.run_id
    evs = _events(services, run_id)
    types = [e.type for e in evs]
    decisions = [e for e in evs if e.type == EventType.MEETING_DECISION]
    assert [d.payload["trigger"] for d in decisions] == [
        "after_planning", "first_build", "before_delivery"]
    # first_build after the builder's passing run_tests; before_delivery between the CEO's
    # declare_done and the tester.
    first_ok = next(i for i, e in enumerate(evs) if e.type == EventType.TOOL_CALL
                    and e.payload.get("tool") == "run_tests")
    starts = {e.payload["trigger"]: i for i, e in enumerate(evs)
              if e.type == EventType.MEETING_STARTED}
    assert starts["first_build"] > first_ok
    assert types.index(EventType.RUN_DONE_DECLARED) < starts["before_delivery"]
    assert starts["before_delivery"] < types.index(EventType.TEST_STARTED)
    assert all(e.payload["skipped"] for e in evs if e.type == EventType.HUMAN_REPLY
               and e.payload.get("kind") == "meeting")
    assert not [e for e in evs if e.type == EventType.MEETING_MESSAGE and e.actor_id == "owner"]
    assert sum(m.kind == "decision" for m in services.store.list_memos(run_id)) == 3
    _assert_no_duplicates(services, run_id)


def test_kill_during_meeting_wait_halts_on_resume(settings: Settings) -> None:
    services, company, llm = _boot(settings, ["after_planning"])
    report = _to_meeting(company)
    run_id = report.run_id
    services.killswitch.engage(run_id, reason="owner pressed kill")
    calls = len(llm.calls)
    after = company.respond(run_id, {"say": "too late"})
    assert after.status == "halted" and after.failure_reason == "killswitch"
    assert after.pending is None
    assert len(llm.calls) == calls  # no LLM call after the kill
    assert not _events(services, run_id, EventType.MEETING_DECISION)
    assert not _team_artifacts(services, run_id)
    with pytest.raises(AicorpError):
        company.respond(run_id, {"skip": True})
    _assert_no_duplicates(services, run_id)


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
    llm = _BigBill(_llm(), "planner@meeting", nth=2)  # round 2, second speaker
    services, company, _ = _boot(settings, ["after_planning"], llm=llm)
    report = _to_meeting(company)
    after = company.respond(report.run_id, {"skip": True})
    assert after.status in ("failed", "halted")
    assert after.failure_reason == "company_budget_exceeded"
    assert after.pending is None
    run_id = report.run_id
    round2 = [e for e in _events(services, run_id, EventType.MEETING_MESSAGE)
              if e.payload["round"] == 2]
    assert [e.payload["speaker"] for e in round2] == ["ceo", "planner"]  # builder never spoke
    assert not _events(services, run_id, EventType.MEETING_DECISION)
    assert services.ledger.company_spent(run_id) >= after.cap_usd


def test_agent_without_budget_is_noted_and_meeting_goes_on(settings: Settings) -> None:
    services, company, _ = _boot(settings, ["after_planning"])
    report = _to_meeting(company)
    run_id = report.run_id
    planner = services.store.get_agent_by_name(run_id, "planner")
    assert planner is not None
    services.store.set_agent_budget(planner.id, 0.0, actor_id="system", reason="test")
    nxt = company.respond(run_id, {"skip": True})
    assert nxt.pending is not None and nxt.pending["round"] == 2
    said = {(t["speaker"], t["round"]): t["text"] for t in nxt.pending["transcript"]}
    assert said[("planner", 2)] == "(no budget to speak)"
    assert said[("builder", 2)] != "(no budget to speak)"
    _assert_no_duplicates(services, run_id)


def test_meetings_off_means_no_meeting_events(settings: Settings) -> None:
    services, company, _ = _boot(settings, [])
    started = company.start(DEMO_GOAL)
    report = company.approve(started.run_id)
    assert report.status == "finished" and report.pending is None
    assert not _events(services, report.run_id, EventType.MEETING_STARTED)
