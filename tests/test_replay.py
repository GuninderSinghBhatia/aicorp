"""V4 replay: folding the recorded event logs into a CompanySnapshot (docs/event-stream.md).

Facts are checked against values worked out by hand from the fixtures (or recomputed from
the raw JSON independently of the folding code), plus small hand-made event sequences for
the derived-activity rules.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest

from aicorp.bus import replay
from aicorp.bus.replay import (
    ACTIVITY_WINDOW,
    CompanySnapshot,
    apply,
    frames,
    snapshot,
    with_activity,
)
from aicorp.models.events import Event

FIXTURES = Path(__file__).parent / "fixtures"
NAMES = ("todo_meeting", "content", "shortener", "killed")
EPS = 1e-9


def _raw(name: str) -> list[dict[str, Any]]:
    return json.loads((FIXTURES / f"v4_{name}.events.json").read_text(encoding="utf-8"))


def _events(name: str) -> list[Event]:
    return [Event.model_validate(e) for e in _raw(name)]


def _by_name(snap: CompanySnapshot) -> dict[str, Any]:
    return {a.name: a for a in snap.agents.values()}


# ---- whole-run facts ------------------------------------------------------------------


@pytest.mark.parametrize("name, status", [
    ("todo_meeting", "finished"), ("content", "finished"), ("shortener", "finished"),
    ("killed", "halted"),
])
def test_final_status(name: str, status: str) -> None:
    snap = snapshot(_events(name))
    assert snap.status == status
    raw = _raw(name)
    assert snap.run_id == raw[0]["run_id"]
    assert snap.last_seq == raw[-1]["seq"]
    assert snap.event_count == len(raw)
    assert snap.pending is None
    if name == "killed":
        assert snap.killed is True
        assert snap.failure_reason == "killswitch"
    else:
        assert snap.killed is False
        assert snap.failure_reason is None
        assert snap.verdict is not None and snap.verdict["passed"] is True


def test_run_header_fields() -> None:
    snap = snapshot(_events("todo_meeting"))
    assert snap.goal == "Build a CLI todo app in Python with add, list, done"
    assert snap.template == "code_company"
    assert snap.cap_usd == 2.0
    assert snap.proposal is not None
    assert [r["name"] for r in snap.proposal["roles"]] == ["planner", "builder", "fixer"]
    assert set(snap.artifacts) == {"acceptance_tests/test_acceptance_todo_cli.py", "SPEC.md",
                                   "todo.py", "test_todo.py"}


def test_content_template_selected_overrides_run_started() -> None:
    raw = _raw("content")
    selected = next(e for e in raw if e["type"] == "org.template_selected")
    assert snapshot(_events("content")).template == selected["payload"]["template"]


@pytest.mark.parametrize("name, hired", [
    ("todo_meeting", [("ceo", "ceo"), ("planner", "planner"), ("builder", "builder"),
                      ("fixer", "fixer"), ("tester", "tester"), ("hr", "hr")]),
    ("content", [("ceo", "ceo"), ("script_writer", None), ("video_editor", None),
                 ("social_manager", None), ("tester", "tester"), ("hr", "hr")]),
    ("shortener", [("ceo", "ceo"), ("planner", "planner"), ("builder", "builder"),
                   ("fixer", "fixer"), ("tester", "tester"), ("hr", "hr"),
                   ("intern1", "intern")]),
    ("killed", [("ceo", "ceo")]),
])
def test_agents_in_hire_order(name: str, hired: list[tuple[str, str | None]]) -> None:
    snap = snapshot(_events(name))
    agents = list(snap.agents.values())
    assert [a.name for a in agents] == [n for n, _ in hired]
    for agent, (_, role) in zip(agents, hired):
        if role is not None:
            assert agent.role == role
    # ids are the agent.hired targets, in that order
    targets = [e["target_id"] for e in _raw(name) if e["type"] == "agent.hired"]
    assert list(snap.agents) == targets


def test_org_tree_and_flags_todo() -> None:
    a = _by_name(snapshot(_events("todo_meeting")))
    ceo = a["ceo"]
    assert ceo.parent_id is None and ceo.reports_to == "owner"
    for n in ("planner", "builder", "fixer"):
        assert a[n].parent_id == ceo.id and a[n].team == "engineering"
    assert a["tester"].protected and a["hr"].protected and not ceo.protected
    assert a["ceo"].budget_usd == pytest.approx(0.3)
    assert a["planner"].status == "idle" and a["fixer"].status == "idle"
    assert a["builder"].status == "active"


@pytest.mark.parametrize("name", NAMES)
def test_spend_matches_budget_charged(name: str) -> None:
    raw = _raw(name)
    total = 0.0
    per_agent: dict[str, float] = defaultdict(float)
    for e in raw:
        if e["type"] == "budget.charged":
            total += e["payload"]["usd"]
            per_agent[e["actor_id"]] += e["payload"]["usd"]
    snap = snapshot(_events(name))
    assert abs(snap.spent_usd - total) < EPS
    assert total > 0
    for agent in snap.agents.values():
        assert abs(agent.spent_usd - per_agent.get(agent.id, 0.0)) < EPS
    assert abs(sum(a.spent_usd for a in snap.agents.values()) - total) < EPS


def test_spend_hand_values() -> None:
    assert abs(snapshot(_events("killed")).spent_usd - 0.002) < EPS
    assert abs(snapshot(_events("shortener")).spent_usd - 0.45) < 1e-6


@pytest.mark.parametrize("name, n_memos", [
    ("todo_meeting", 8), ("content", 10), ("shortener", 11), ("killed", 0),
])
def test_memos_read_flags_and_unread(name: str, n_memos: int) -> None:
    raw = _raw(name)
    read_ids = {e["target_id"] for e in raw if e["type"] == "memo.read"}
    snap = snapshot(_events(name))
    assert len(snap.memos) == n_memos
    sent = [e for e in raw if e["type"] == "memo.sent"]
    assert [m.id for m in snap.memos] == [e["payload"]["memo_id"] for e in sent]
    assert [m.seq for m in snap.memos] == [e["seq"] for e in sent]
    for memo in snap.memos:
        assert memo.read == (memo.id in read_ids)
    expected_unread: dict[str, int] = defaultdict(int)
    for memo in snap.memos:
        if not memo.read and memo.to_id in snap.agents:
            expected_unread[memo.to_id] += 1
    for agent in snap.agents.values():
        assert agent.unread == expected_unread.get(agent.id, 0)


def test_todo_memo_hand_facts() -> None:
    snap = snapshot(_events("todo_meeting"))
    a = _by_name(snap)
    assert sum(m.read for m in snap.memos) == 7
    assert a["ceo"].unread == 1  # the tester's verdict memo, sent at the very end
    first = snap.memos[0]
    assert first.from_id == "owner" and first.to_id == a["ceo"].id and first.kind == "task"
    last = snap.memos[-1]
    assert last.from_id == a["tester"].id and last.kind == "review" and not last.read
    assert all(isinstance(m.artifact_refs, list) for m in snap.memos)


def test_todo_meetings() -> None:
    snap = snapshot(_events("todo_meeting"))
    assert [m.trigger for m in snap.meetings] == ["after_planning", "first_build",
                                                  "before_delivery"]
    kickoff = snap.meetings[0]
    assert kickoff.id == "01M7MW57E9GR4NJCBNV1AF7G87"  # the meeting.started event's id
    assert kickoff.participant_names == ["ceo", "planner", "builder", "fixer"]
    owner_lines = [t for t in kickoff.transcript if t.speaker == "owner"]
    assert len(owner_lines) == 1
    assert owner_lines[0].text == "Keep it standard-library only and make done idempotent."
    assert owner_lines[0].round == 1 and owner_lines[0].seq == 35
    assert len(kickoff.transcript) == 9
    assert [len(m.transcript) for m in snap.meetings] == [9, 6, 6]
    for meeting in snap.meetings:
        assert meeting.open is False
        assert meeting.decision and meeting.decision.startswith("Decision")
    assert snap.meetings[1].owner_input == []


def test_meeting_open_until_decision() -> None:
    events = _events("todo_meeting")
    mid = snapshot(events, at_seq=51)
    assert len(mid.meetings) == 1 and mid.meetings[0].open and mid.meetings[0].decision is None
    assert snapshot(events, at_seq=52).meetings[0].open is False


def test_shortener_hiring_freeze() -> None:
    events = _events("shortener")
    assert snapshot(events).hiring_frozen is True
    freeze_seq = next(e.seq for e in events if e.type == "freeze.on")
    assert snapshot(events, at_seq=freeze_seq - 1).hiring_frozen is False
    assert snapshot(events, at_seq=freeze_seq).hiring_frozen is True
    assert any(s.hiring_frozen for _, s in frames(events))


def test_verdict_passed() -> None:
    for name in ("todo_meeting", "content", "shortener"):
        verdict = snapshot(_events(name)).verdict
        assert verdict is not None
        assert verdict["passed"] is True and verdict["exit_code"] == 0
    assert snapshot(_events("killed")).verdict is None


def test_pending_org_approval_then_cleared() -> None:
    events = _events("killed")
    at = snapshot(events, at_seq=580)
    assert at.status == "awaiting_approval"
    assert at.pending is not None and at.pending.kind == "org_approval" and at.pending.seq == 580
    assert at.pending.payload["proposal_event_id"] == "01M7MWFZDEPSZEPQPMH1DY8FWY"
    killed = snapshot(events, at_seq=875)
    assert killed.killed and killed.pending is not None
    after = snapshot(events, at_seq=876)
    assert after.pending is None and after.status == "awaiting_approval"
    end = snapshot(events)
    assert end.pending is None and end.status == "halted"


def test_pending_meeting_then_cleared() -> None:
    events = _events("todo_meeting")
    snap = snapshot(events, at_seq=33)
    assert snap.pending is not None and snap.pending.kind == "meeting"
    assert snap.pending.payload["round"] == 1 and snap.status == "running"
    assert snapshot(events, at_seq=34).pending is None


def test_status_progression_todo() -> None:
    events = _events("todo_meeting")
    assert snapshot(events, at_seq=1).status == "planning"
    assert snapshot(events, at_seq=6).status == "awaiting_approval"
    assert snapshot(events, at_seq=8).status == "running"
    assert snapshot(events, at_seq=168).status == "running"
    assert snapshot(events, at_seq=169).status == "finished"


# ---- slicing and frames -----------------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
def test_at_seq_equals_folding_a_prefix(name: str) -> None:
    events = _events(name)
    for i in range(0, len(events), max(1, len(events) // 12)):
        at = events[i].seq
        assert snapshot(events, at_seq=at) == snapshot(events[: i + 1])
    # a seq inside a gap folds everything before it
    assert snapshot(events, at_seq=events[-1].seq + 100) == snapshot(events)


@pytest.mark.parametrize("name", NAMES)
def test_frames(name: str) -> None:
    events = _events(name)
    out = list(frames(events))
    assert len(out) == len(events)
    assert [e for e, _ in out] == events
    for i in (0, len(events) // 2, len(events) - 1):
        assert out[i][1] == snapshot(events[: i + 1])
    assert out[-1][1] == snapshot(events)
    # frames are independent copies
    out[0][1].agents.clear()
    assert out[-1][1].agents


@pytest.mark.parametrize("name", NAMES)
def test_snapshot_json_round_trips(name: str) -> None:
    snap = snapshot(_events(name))
    data = json.loads(json.dumps(snap.model_dump(mode="json")))
    assert CompanySnapshot.model_validate(data) == snap
    assert list(data["agents"]) == list(snap.agents)


def test_apply_needs_no_services(monkeypatch: pytest.MonkeyPatch) -> None:
    import aicorp.services as services_mod

    def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("replay must not build services")

    monkeypatch.setattr(services_mod, "build_services", boom)
    snap = CompanySnapshot()
    for event in _events("killed"):
        assert apply(snap, event) is snap
    assert snap.status == "halted"
    assert all(a.activity == "idle" for a in snap.agents.values())  # apply leaves activity


# ---- activity rules on hand-made sequences ----------------------------------------

RUN = "R1"
A, B = "agentA", "agentB"


class _Log:
    def __init__(self) -> None:
        self.events: list[Event] = []

    def add(self, type_: str, actor: str = "system", target: str | None = None,
            **payload: Any) -> Event:
        event = Event(seq=len(self.events) + 1, company_id=RUN, run_id=RUN, type=type_,
                      actor_id=actor, target_id=target, payload=payload)
        self.events.append(event)
        return event

    def snap(self) -> CompanySnapshot:
        return snapshot(self.events)


def _company() -> _Log:
    log = _Log()
    log.add("run.started", "owner", goal="g", template="code_company", budget_usd=1.0)
    log.add("agent.hired", "system", A, name="a", role="ceo", team="leadership",
            parent_id=None, reports_to="owner", budget_usd=0.5, protected=False)
    log.add("agent.hired", A, B, name="b", role="builder", team="engineering",
            parent_id=A, reports_to=A, budget_usd=0.2, protected=False)
    log.add("org.approved", "owner", roles=[])
    return log


def test_activity_idle_before_any_call() -> None:
    snap = _company().snap()
    assert snap.status == "running"
    assert snap.agents[A].activity == "idle" and snap.agents[B].activity == "idle"


def test_activity_working_window() -> None:
    log = _company()
    call = log.add("llm.call", A)
    assert log.snap().agents[A].activity == "working"
    assert log.snap().agents[A].last_active_seq == call.seq
    for _ in range(ACTIVITY_WINDOW):
        log.add("hr.report", B)  # only bumps last_seq
    assert log.snap().last_seq - call.seq == ACTIVITY_WINDOW
    assert log.snap().agents[A].activity == "working"  # <= window
    log.add("hr.report", B)
    assert log.snap().agents[A].activity == "idle"  # one past the window
    log.add("tool.call", A)
    assert log.snap().agents[A].activity == "working"
    assert log.snap().agents[B].activity == "idle"


def test_activity_unknown_actor_ignored() -> None:
    log = _company()
    log.add("llm.call", "stranger")
    log.add("tool.denied", "stranger", tool="hire")
    log.add("agent.idle", "system", "stranger")
    snap = log.snap()
    assert set(snap.agents) == {A, B}
    assert all(a.activity == "idle" for a in snap.agents.values())


def test_activity_blocked_after_tool_denied() -> None:
    log = _company()
    log.add("llm.call", A)
    denied = log.add("tool.denied", A, tool="hire", reason="frozen")
    snap = log.snap()
    assert snap.agents[A].blocked_seq == denied.seq
    assert snap.agents[A].activity == "blocked"
    log.add("llm.call", A)  # a later call clears it
    assert log.snap().agents[A].activity == "working"


def test_activity_blocked_after_agent_budget_exceeded() -> None:
    log = _company()
    log.add("llm.call", B)
    log.add("budget.exceeded", "system", B, scope="agent", agent_id=B)
    assert log.snap().agents[B].activity == "blocked"
    # company scope does not block an agent
    log2 = _company()
    log2.add("llm.call", B)
    log2.add("budget.exceeded", "system", None, scope="company", agent_id=B)
    assert log2.snap().agents[B].activity == "working"
    assert log2.snap().agents[B].blocked_seq == 0


def test_activity_idle_status_and_reactivated() -> None:
    log = _company()
    log.add("llm.call", B)
    log.add("agent.idle", "system", B, reason="quiet")
    assert log.snap().agents[B].status == "idle"
    assert log.snap().agents[B].activity == "idle"
    log.add("agent.reactivated", "system", B, reason="memo")
    assert log.snap().agents[B].status == "active"
    assert log.snap().agents[B].activity == "working"


def test_activity_retired_wins() -> None:
    log = _company()
    log.add("llm.call", B)
    log.add("agent.retired", A, B, reason="done")
    snap = log.snap()
    assert snap.agents[B].status == "retired" and snap.agents[B].activity == "retired"
    log.add("run.finished", "system", reason=None)
    assert log.snap().agents[B].activity == "retired"  # retired before terminal check


@pytest.mark.parametrize("terminal", [
    ("run.finished", {"reason": None}, "finished", None),
    ("run.failed", {"status": "halted", "reason": "killswitch"}, "halted", "killswitch"),
    ("run.failed", {"status": "failed", "reason": "cap"}, "failed", "cap"),
    ("run.failed", {"status": "weird", "reason": "x"}, "failed", "x"),
])
def test_terminal_run_makes_everyone_idle(terminal: tuple[str, dict[str, Any], str,
                                                          str | None]) -> None:
    type_, payload, status, reason = terminal
    log = _company()
    log.add("llm.call", A)
    log.add("tool.denied", B, tool="x")
    snap = log.snap()
    assert snap.agents[A].activity == "working" and snap.agents[B].activity == "blocked"
    log.add("human.interrupt", "system", "owner", kind="meeting", round=1)
    log.add(type_, "system", **payload)
    snap = log.snap()
    assert snap.status == status and snap.failure_reason == reason
    assert snap.pending is None
    assert {a.activity for a in snap.agents.values()} == {"idle"}


def test_with_activity_returns_a_copy() -> None:
    log = _company()
    log.add("llm.call", A)
    raw = CompanySnapshot()
    for event in log.events:
        apply(raw, event)
    assert raw.agents[A].activity == "idle"
    view = with_activity(raw)
    assert view.agents[A].activity == "working"
    assert raw.agents[A].activity == "idle"
    assert view is not raw


# ---- other literal rules ------------------------------------------------------------


def test_shortener_builder_budget_after_allocation() -> None:
    events = _events("shortener")
    alloc = next(e for e in events if e.type == "budget.allocated")
    before = _by_name(snapshot(events, at_seq=alloc.seq - 1))["builder"]
    assert before.budget_usd == pytest.approx(0.15)
    end = _by_name(snapshot(events))["builder"]
    assert end.id == alloc.target_id
    assert abs(end.budget_usd - 0.12) < EPS


def test_budget_allocated_rule() -> None:
    log = _company()
    log.add("budget.allocated", "system", B, name="b", old=0.2, new=0.05, reason="carve")
    log.add("budget.allocated", "system", "stranger", old=1.0, new=2.0, reason="x")
    snap = log.snap()
    assert snap.agents[B].budget_usd == 0.05
    assert snap.agents[A].budget_usd == 0.5
    assert set(snap.agents) == {A, B}


def test_agent_reparented_rule() -> None:
    log = _company()
    c = "agentC"
    log.add("agent.hired", B, c, name="c", role="intern", team="engineering",
            parent_id=B, reports_to=B, budget_usd=0.05, protected=False)
    log.add("agent.retired", A, B, reason="done")
    log.add("agent.reparented", "system", c, name="c", old_parent_id=B, new_parent_id=A,
            reports_to=A, reason="manager retired")
    log.add("agent.reparented", "system", "stranger", new_parent_id=A, reports_to=A)
    snap = log.snap()
    assert snap.agents[c].parent_id == A and snap.agents[c].reports_to == A
    assert set(snap.agents) == {A, B, c}
    log.add("agent.reparented", "system", c, new_parent_id=None, reports_to="owner")
    snap = log.snap()
    assert snap.agents[c].parent_id is None and snap.agents[c].reports_to == "owner"


def test_memo_rules() -> None:
    log = _company()
    log.add("memo.sent", A, B, memo_id="m1", kind="task", subject="s", body="b",
            thread_id=None)
    log.add("memo.sent", B, "owner", memo_id="m2", kind="status", subject="s2",
            artifact_refs=["x"], thread_id="t")
    snap = log.snap()
    assert snap.agents[B].unread == 1
    assert snap.memos[0].artifact_refs == [] and snap.memos[1].artifact_refs == ["x"]
    assert snap.memos[1].to_id == "owner" and snap.memos[1].thread_id == "t"
    log.add("memo.read", B, "m1")
    log.add("memo.read", B, "m1")  # already read: no change
    log.add("memo.read", "owner", "m2")  # recipient not an agent
    log.add("memo.read", B, "nope")  # unknown memo
    snap = log.snap()
    assert snap.agents[B].unread == 0
    assert [m.read for m in snap.memos] == [True, True]


def test_freeze_off_and_reply_and_rehire() -> None:
    log = _company()
    log.add("freeze.on", "hr", reason="r")
    log.add("freeze.off", "hr", reason="r")
    log.add("budget.charged", "system", usd=0.25)  # run total only
    snap = log.snap()
    assert snap.hiring_frozen is False
    assert snap.spent_usd == 0.25 and all(a.spent_usd == 0 for a in snap.agents.values())
    log.add("artifact.written", B, path="a.txt", artifact_id="x1")
    log.add("artifact.written", B, path="a.txt", artifact_id="x2")
    assert log.snap().artifacts == {"a.txt": "x2"}


def test_unhandled_types_only_bump_counters() -> None:
    log = _company()
    before = log.snap()
    log.add("hr.report", "hr", "owner", superstep=1)
    log.add("budget.warning", "system", B, fraction=0.8)
    after = log.snap()
    assert after.event_count == before.event_count + 2
    assert after.last_seq == before.last_seq + 2
    assert after.model_dump(exclude={"event_count", "last_seq"}) == \
        before.model_dump(exclude={"event_count", "last_seq"})


def test_module_has_no_llm_imports() -> None:
    source = Path(replay.__file__).read_text(encoding="utf-8")
    for forbidden in ("LangChainLLM", "FakeLLM", "build_services", "langgraph"):
        assert forbidden not in source


def test_agents_are_idle_while_the_owner_is_asked() -> None:
    """Rule 2b: while a human.interrupt is pending (approval or a meeting seat) nobody is
    "working" — the company waits on the owner (seen in the V4 browser demo)."""
    events = _events("todo_meeting")
    seat = next(e for e in events
                if e.type == "human.interrupt" and e.payload.get("kind") == "meeting")
    snap = snapshot(events, at_seq=seat.seq)
    assert snap.pending is not None and snap.pending.kind == "meeting"
    assert {a.activity for a in snap.agents.values()} == {"idle"}
    # Without the pending seat (one event earlier) the meeting speakers were working.
    before = snapshot(events, at_seq=seat.seq - 1)
    assert "working" in {a.activity for a in before.agents.values()}
