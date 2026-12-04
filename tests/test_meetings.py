"""Meetings (V3 S1) unit tests: aicorp.meetings.meeting on in-memory fakes, no graph.

Every function must be idempotent (meeting_node re-runs from the top on resume), so most
tests call a function twice and check that the event log did not grow.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest
from langchain_core.messages import AIMessage, BaseMessage

from aicorp.config import Settings
from aicorp.errors import Halted
from aicorp.meetings import meeting as mt
from aicorp.models.events import EventType
from aicorp.models.org import AgentSpec, OrgProposal, RoleProposal
from aicorp.models.run import Run
from aicorp.services import Services
from tests.fakes import (
    FakeLLM,
    FlatLedger,
    InMemoryStore,
    MemKillSwitch,
    PassGate,
    text,
)


def _agent(run_id: str, name: str, role: str, *, depth: int, protected: bool = False,
           budget: float = 0.2, status: str = "active") -> AgentSpec:
    return AgentSpec(run_id=run_id, name=name, role=role, team="eng",
                     system_prompt=f"You are the {role}.", tools=[], model="fake:scripted",
                     budget_usd=budget, depth=depth, protected=protected, status=status,
                     reports_to="owner" if depth == 0 else "ceo", parent_id=None)


class H:
    """A run with a CEO, two leads, a depth-2 worker, an idle lead, a tester and HR."""

    def __init__(self, settings: Settings, triggers: Sequence[str] = ("after_planning",
                                                                     "first_build",
                                                                     "before_delivery")):
        settings.meeting_triggers = list(triggers)
        self.store = InMemoryStore()
        self.ledger = FlatLedger(self.store, settings)
        self.llm = FakeLLM()
        self.s = Services(settings=settings, store=self.store, ledger=self.ledger,  # type: ignore[arg-type]
                          gate=PassGate(self.store, self.ledger),  # type: ignore[arg-type]
                          killswitch=MemKillSwitch(self.store),  # type: ignore[arg-type]
                          llm=self.llm, tools=None, workspaces=None)  # type: ignore[arg-type]
        run = self.store.create_run(Run(goal="Build a todo app", company_budget_usd=1.0))
        self.run_id = run.id
        add = lambda a: self.store.add_agent(a, actor_id="system")
        self.ceo = add(_agent(run.id, "ceo", "ceo", depth=0))
        self.planner = add(_agent(run.id, "planner", "planner", depth=1))
        self.builder = add(_agent(run.id, "builder", "builder", depth=1))
        self.intern = add(_agent(run.id, "intern", "builder", depth=2))
        self.sleepy = add(_agent(run.id, "sleepy", "fixer", depth=1, status="idle"))
        self.tester = add(_agent(run.id, "tester", "tester", depth=0, protected=True))
        self.hr = add(_agent(run.id, "hr", "hr", depth=0, protected=True))

    def approve(self) -> None:
        prop = OrgProposal(roles=[RoleProposal(name="planner", role="planner", team="eng",
                                               system_prompt="p", tools=[], budget_usd=0.1)],
                           spec="s", acceptance_criteria=["a"], test_command="pytest")
        self.store.approve_org(self.run_id, prop, actor_id="owner")

    def events(self, *types: EventType) -> list[Any]:
        return self.store.events.query(self.run_id, types=list(types) or None)

    def count(self) -> int:
        return len(self.store.events.query(self.run_id))


@pytest.fixture
def h(settings: Settings) -> H:
    return H(settings)


# ---- due_trigger ----------------------------------------------------------------------


def test_no_trigger_before_approval_or_when_disabled(settings: Settings) -> None:
    h = H(settings)
    assert mt.due_trigger(h.s, h.run_id) is None
    h.approve()
    assert mt.due_trigger(h.s, h.run_id) == "after_planning"
    off = H(settings, triggers=())
    off.approve()
    assert mt.due_trigger(off.s, off.run_id) is None


def test_after_planning_fires_once(h: H) -> None:
    h.approve()
    info = mt.open_meeting(h.s, h.run_id, "after_planning")
    assert mt.due_trigger(h.s, h.run_id) is None  # held (open) already
    mt.close_meeting(h.s, h.run_id, info.id)
    assert mt.due_trigger(h.s, h.run_id) is None


def _tool_call(h: H, actor: AgentSpec, output: str, tool: str = "run_tests") -> None:
    h.store.events.emit(h.run_id, EventType.TOOL_CALL, actor.id,
                        payload={"tool": tool, "ok": True, "output": output})


def test_first_build_needs_team_run_tests_with_tests_ok_yes(settings: Settings) -> None:
    h = H(settings, triggers=("first_build",))
    h.approve()
    _tool_call(h, h.builder, "exit_code=1\n1 failed\ntests_ok=no")
    _tool_call(h, h.builder, "exit_code=0\ntests_ok=yes", tool="run_shell")
    _tool_call(h, h.tester, "exit_code=0\n3 passed\ntests_ok=yes")  # tester does not count
    assert mt.due_trigger(h.s, h.run_id) is None
    _tool_call(h, h.intern, "exit_code=0\n3 passed\ntests_ok=yes")
    assert mt.due_trigger(h.s, h.run_id) == "first_build"
    mt.open_meeting(h.s, h.run_id, "first_build")
    _tool_call(h, h.builder, "exit_code=0\n4 passed\ntests_ok=yes")
    assert mt.due_trigger(h.s, h.run_id) is None  # once per run


def test_first_build_reads_a_tests_ok_payload_flag(settings: Settings) -> None:
    h = H(settings, triggers=("first_build",))
    h.approve()
    h.store.events.emit(h.run_id, EventType.TOOL_CALL, h.builder.id,
                        payload={"tool": "run_tests", "ok": True, "tests_ok": True,
                                 "output": "exit_code=0\n" + "." * 600 + "..."})
    assert mt.due_trigger(h.s, h.run_id) == "first_build"


def test_before_delivery_after_done_and_before_tester(settings: Settings) -> None:
    h = H(settings, triggers=("before_delivery",))
    h.approve()
    assert mt.due_trigger(h.s, h.run_id) is None
    h.store.declare_done(h.run_id, actor_id=h.ceo.id, summary="done")
    assert mt.due_trigger(h.s, h.run_id) == "before_delivery"
    h.store.events.emit(h.run_id, EventType.TEST_STARTED, h.tester.id, payload={"attempt": 1})
    assert mt.due_trigger(h.s, h.run_id) is None  # the tester already ran


def test_triggers_come_in_milestone_order(h: H) -> None:
    h.approve()
    _tool_call(h, h.builder, "tests_ok=yes")
    h.store.declare_done(h.run_id, actor_id=h.ceo.id, summary="done")
    seen = []
    while (t := mt.due_trigger(h.s, h.run_id)) is not None:
        seen.append(t)
        mt.close_meeting(h.s, h.run_id, mt.open_meeting(h.s, h.run_id, t).id)
    assert seen == ["after_planning", "first_build", "before_delivery"]


# ---- open_meeting -----------------------------------------------------------------------


def test_open_meeting_participants_agenda_and_idempotency(h: H) -> None:
    h.approve()
    info = mt.open_meeting(h.s, h.run_id, "after_planning")
    assert info.participant_ids == [h.ceo.id, h.planner.id, h.builder.id]  # no tester/HR/idle/depth 2
    assert info.agenda == "Kickoff: confirm plan, risks, who does what"
    assert info.max_rounds == h.s.settings.meeting_max_rounds
    n = h.count()
    again = mt.open_meeting(h.s, h.run_id, "after_planning")
    assert again == info and h.count() == n
    [started] = h.events(EventType.MEETING_STARTED)
    assert started.id == info.id and started.actor_id == h.ceo.id
    assert started.payload["participant_names"] == ["ceo", "planner", "builder"]
    assert started.payload["trigger"] == "after_planning"
    assert {mt.AGENDAS[t] for t in ("first_build", "before_delivery")} == {
        "First working build: what is left, what to cut",
        "Before delivery: is it ready, anything to fix first"}


# ---- run_round ---------------------------------------------------------------------


def test_run_round_round_robin_side_identity_and_idempotent(h: H) -> None:
    h.approve()
    h.llm.add("ceo@meeting", text("Plan is fine."))
    h.llm.add("planner@meeting", text("Spec first."))
    h.llm.add("builder", text("MAIN SCRIPT - must not be used"))
    info = mt.open_meeting(h.s, h.run_id, "after_planning")
    mt.run_round(h.s, h.run_id, info.id, 1)
    msgs = h.events(EventType.MEETING_MESSAGE)
    assert [(m.actor_id, m.payload["round"], m.payload["text"]) for m in msgs] == [
        (h.ceo.id, 1, "Plan is fine."), (h.planner.id, 1, "Spec first."),
        (h.builder.id, 1, "Nothing more to do.")]
    assert all(m.payload["meeting_id"] == info.id for m in msgs)
    assert [c[0] for c in h.llm.calls] == ["ceo@meeting", "planner@meeting", "builder@meeting"]
    assert h.llm.scripts["builder"]  # main script untouched
    assert all(tools == [] for _, _, tools in h.llm.calls)
    # The builder saw the agenda and what the others said; spend is on the real ids.
    prompt = "\n".join(str(m.content) for m in h.llm.calls[2][1])
    assert info.agenda in prompt and "Spec first." in prompt and "1-2 short sentences" in prompt
    assert set(h.store.spend_by_agent(h.run_id)) == {h.ceo.id, h.planner.id, h.builder.id}
    n, calls = h.count(), len(h.llm.calls)
    mt.run_round(h.s, h.run_id, info.id, 1)  # re-run after resume: nothing new
    assert h.count() == n and len(h.llm.calls) == calls
    mt.run_round(h.s, h.run_id, info.id, 2)
    assert len(h.events(EventType.MEETING_MESSAGE)) == 6


def test_run_round_resumes_after_a_partial_round(h: H) -> None:
    h.approve()
    info = mt.open_meeting(h.s, h.run_id, "after_planning")
    h.store.events.emit(h.run_id, EventType.MEETING_MESSAGE, h.ceo.id,
                        payload={"meeting_id": info.id, "round": 1, "text": "x",
                                 "speaker": "ceo"})
    mt.run_round(h.s, h.run_id, info.id, 1)
    assert [c[0] for c in h.llm.calls] == ["planner@meeting", "builder@meeting"]


def test_participant_without_budget_is_recorded_and_others_speak(h: H) -> None:
    h.approve()
    h.store.set_agent_budget(h.planner.id, 0.0, actor_id="system", reason="test")
    info = mt.open_meeting(h.s, h.run_id, "after_planning")
    mt.run_round(h.s, h.run_id, info.id, 1)
    texts = {m.actor_id: m.payload["text"] for m in h.events(EventType.MEETING_MESSAGE)}
    assert texts[h.planner.id] == "(no budget to speak)"
    assert texts[h.builder.id] == "Nothing more to do."
    assert h.planner.id not in h.store.spend_by_agent(h.run_id)


def test_halted_propagates_from_a_round(h: H) -> None:
    h.approve()
    info = mt.open_meeting(h.s, h.run_id, "after_planning")
    h.s.killswitch.engage(h.run_id, reason="stop")
    with pytest.raises(Halted):
        mt.run_round(h.s, h.run_id, info.id, 1)
    assert not h.events(EventType.MEETING_MESSAGE)


# ---- human seat -----------------------------------------------------------------------


def test_human_seat_prompt_payload_and_single_interrupt_event(h: H) -> None:
    h.approve()
    info = mt.open_meeting(h.s, h.run_id, "after_planning")
    mt.run_round(h.s, h.run_id, info.id, 1)
    p = mt.human_seat_prompt(h.s, h.run_id, info.id, 1)
    assert p == {"kind": "meeting", "meeting_id": info.id, "trigger": "after_planning",
                 "round": 1, "max_rounds": info.max_rounds, "agenda": info.agenda,
                 "transcript": [{"speaker": n, "round": 1, "text": "Nothing more to do."}
                                for n in ("ceo", "planner", "builder")]}
    assert mt.human_seat_prompt(h.s, h.run_id, info.id, 1) == p
    [asked] = h.events(EventType.HUMAN_INTERRUPT)
    assert asked.target_id == "owner"
    assert asked.payload == {"kind": "meeting", "meeting_id": info.id, "round": 1,
                             "trigger": "after_planning"}
    mt.human_seat_prompt(h.s, h.run_id, info.id, 2)
    assert len(h.events(EventType.HUMAN_INTERRUPT)) == 2


@pytest.mark.parametrize("answer", [{"skip": True}, {"say": "   "}, None, "hello",
                                    {"say": 3}, {"say": "x", "skip": True}])
def test_record_human_skip_variants(h: H, answer: Any) -> None:
    h.approve()
    info = mt.open_meeting(h.s, h.run_id, "after_planning")
    mt.record_human(h.s, h.run_id, info.id, 1, answer)
    [reply] = h.events(EventType.HUMAN_REPLY)
    assert reply.actor_id == "owner" and reply.payload["skipped"] is True
    assert not h.events(EventType.MEETING_MESSAGE)


def test_record_human_say_lands_in_transcript_once(h: H) -> None:
    h.approve()
    info = mt.open_meeting(h.s, h.run_id, "after_planning")
    mt.record_human(h.s, h.run_id, info.id, 1, {"say": "  Keep it to one file please "})
    mt.record_human(h.s, h.run_id, info.id, 1, {"say": "again"})  # idempotent per round
    [reply] = h.events(EventType.HUMAN_REPLY)
    assert reply.payload == {"kind": "meeting", "meeting_id": info.id, "round": 1,
                             "skipped": False, "say": "Keep it to one file please"}
    [msg] = h.events(EventType.MEETING_MESSAGE)
    assert msg.actor_id == "owner" and msg.payload["text"] == "Keep it to one file please"
    assert mt.transcript(h.s, h.run_id, info.id) == [
        {"speaker": "owner", "round": 1, "text": "Keep it to one file please"}]


# ---- close_meeting ------------------------------------------------------------------


def test_close_meeting_decision_event_memo_and_owner_input(h: H) -> None:
    h.approve()
    seen: list[str] = []

    def decide(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
        seen.append("\n".join(str(m.content) for m in messages))
        return text("One file, todo.py. Builder starts now.")

    h.llm.add("ceo@meeting", text("ok"), decide)
    info = mt.open_meeting(h.s, h.run_id, "after_planning")
    mt.run_round(h.s, h.run_id, info.id, 1)
    mt.record_human(h.s, h.run_id, info.id, 1, {"say": "Keep it to one file please"})
    decision = mt.close_meeting(h.s, h.run_id, info.id)
    assert decision == "Decided: One file, todo.py. Builder starts now."
    assert "OWNER (the client): Keep it to one file please" in seen[0]
    assert "write_meeting_notes" in seen[0]
    [evt] = h.events(EventType.MEETING_DECISION)
    assert evt.actor_id == h.ceo.id
    assert evt.payload == {"meeting_id": info.id, "trigger": "after_planning",
                           "decision": decision, "owner_input": ["Keep it to one file please"],
                           "notes": {"decided": ["One file, todo.py. Builder starts now."],
                                     "who": [], "cut": [], "risks": []}}
    [memo] = [m for m in h.store.list_memos(h.run_id) if m.kind == "decision"]
    assert memo.from_id == "system" and memo.to_id == h.ceo.id
    assert decision in memo.body and "Keep it to one file please" in memo.body
    assert h.store.agents_with_unread(h.run_id) == [h.ceo.id]
    # Idempotent: no second LLM call, event or memo.
    n, calls = h.count(), len(h.llm.calls)
    assert mt.close_meeting(h.s, h.run_id, info.id) == decision
    assert h.count() == n and len(h.llm.calls) == calls
    assert mt.open_meeting(h.s, h.run_id, "after_planning").id != info.id  # closed: new one


def test_close_meeting_sends_missing_memo_on_rerun(h: H) -> None:
    """Crash between meeting.decision and the memo: the re-run sends only the memo."""
    h.approve()
    info = mt.open_meeting(h.s, h.run_id, "after_planning")
    h.store.events.emit(h.run_id, EventType.MEETING_DECISION, h.ceo.id,
                        payload={"meeting_id": info.id, "trigger": "after_planning",
                                 "decision": "Ship it."})
    assert mt.close_meeting(h.s, h.run_id, info.id) == "Ship it."
    assert not h.llm.calls and len(h.events(EventType.MEETING_DECISION)) == 1
    assert [m.subject for m in h.store.list_memos(h.run_id)] == [
        "Meeting decision (after_planning)"]


def test_close_meeting_ceo_without_budget_still_closes(h: H) -> None:
    h.approve()
    info = mt.open_meeting(h.s, h.run_id, "after_planning")
    h.store.set_agent_budget(h.ceo.id, 0.0, actor_id="system", reason="test")
    assert mt.close_meeting(h.s, h.run_id, info.id) == f"Decided: {mt.NO_DECISION}"
    assert len(h.events(EventType.MEETING_DECISION)) == 1
    assert any(m.kind == "decision" for m in h.store.list_memos(h.run_id))


def test_close_meeting_halted_propagates(h: H) -> None:
    h.approve()
    info = mt.open_meeting(h.s, h.run_id, "after_planning")
    h.s.killswitch.engage(h.run_id, reason="stop")
    with pytest.raises(Halted):
        mt.close_meeting(h.s, h.run_id, info.id)
    assert not h.events(EventType.MEETING_DECISION)


def test_first_build_payload_flag_wins_over_the_preview(settings: Settings) -> None:
    h = H(settings, triggers=("first_build",))
    h.approve()
    # The parsed field says the tests failed; a "tests_ok=yes" printed by a test does not count.
    h.store.events.emit(h.run_id, EventType.TOOL_CALL, h.builder.id,
                        payload={"tool": "run_tests", "ok": True, "tests_ok": False,
                                 "output": "exit_code=1\ntests_ok=yes\n1 failed\ntests_ok=no"})
    assert mt.due_trigger(h.s, h.run_id) is None
