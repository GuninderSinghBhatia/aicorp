"""Agent-only meetings (work modes spec §5): no owner seat, one short round, readable notes."""

from __future__ import annotations

from langchain_core.messages import AIMessage

from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL, build_demo_llm
from aicorp.meetings import meeting
from aicorp.models.events import EventType
from aicorp.runtime.company import Company
from aicorp.runtime.fake_llm import text, tool_call
from aicorp.services import build_services


def test_render_notes_skips_empty() -> None:
    notes = {"decided": ["Ship login first", "No themes"], "who": ["Ana: API"],
             "cut": [], "risks": []}
    assert meeting.render_notes(notes) == "Decided: Ship login first; No themes\nWho: Ana: API"


def test_notes_from_tool_call() -> None:
    msg = tool_call("write_meeting_notes", {"decided": ["a"], "who": ["b"], "cut": ["c"],
                                            "risks": ["d", "e", "f", "g", "h"]})
    notes = meeting.parse_notes(msg)
    assert notes == {"decided": ["a"], "who": ["b"], "cut": ["c"], "risks": ["d", "e", "f", "g"]}


def test_notes_fallback_plain_text() -> None:
    notes = meeting.parse_notes(text("We proceed with the plan."))
    assert notes == {"decided": ["We proceed with the plan."], "who": [], "cut": [], "risks": []}
    assert meeting.parse_notes(AIMessage(content="")) is None


def test_meeting_never_interrupts(settings: Settings) -> None:
    settings.meeting_triggers = ["after_planning", "first_build", "before_delivery"]
    services = build_services(settings, llm=build_demo_llm())
    company = Company(services)
    started = company.start(DEMO_GOAL)
    report = company.approve(started.run_id)
    assert report.status == "finished", report.failure_reason
    asks = services.store.events.query(report.run_id, types=[EventType.HUMAN_INTERRUPT])
    assert [e.payload.get("kind") for e in asks] == ["org_approval"]
    decisions = services.store.events.query(report.run_id, types=[EventType.MEETING_DECISION])
    assert len(decisions) == 3
    for d in decisions:
        assert set(d.payload["notes"]) == {"decided", "who", "cut", "risks"}
        assert d.payload["notes"]["decided"]
        assert d.payload["decision"].startswith("Decided: ")
    msgs = services.store.events.query(report.run_id, types=[EventType.MEETING_MESSAGE])
    assert msgs and all(m.payload["round"] == 1 for m in msgs)
    assert all(len(m.payload["text"]) <= 403 for m in msgs)
