"""V3 fix: the before-delivery meeting's decision is acted on (REAL graph, scripted todo
demo company, only the before_delivery trigger on).

- The CEO reads the decision memo before the tester runs (dispatcher sends the CEO first).
- If the CEO then assigns follow-up work ("fix X first"), delivery is put on hold:
  done_declared is cleared, the CEO gets a system memo (the memo.sent event records the
  change), the team works, and the tester only runs after the CEO declares done again.
- Each step happens once per run: no second meeting, no second hold.
"""

from __future__ import annotations

from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL, build_demo_llm
from aicorp.models.events import Event, EventType
from aicorp.runtime.company import Company, RunReport
from aicorp.runtime.dispatcher import HOLD_SUBJECT
from aicorp.runtime.fake_llm import FakeLLM, text, tool_call
from aicorp.services import Services, build_services


def _run(settings: Settings, llm: FakeLLM) -> tuple[Services, RunReport]:
    settings.meeting_triggers = ["before_delivery"]
    services = build_services(settings, llm=llm)
    company = Company(services)
    report = company.approve(company.start(DEMO_GOAL).run_id)
    seats = 0
    while report.pending is not None:
        assert report.pending["kind"] == "meeting"
        assert report.pending["trigger"] == "before_delivery"
        seats += 1
        report = company.respond(report.run_id, {"skip": True})
    assert seats == 2  # one meeting, two rounds
    return services, report


def _evs(s: Services, run_id: str) -> list[Event]:
    return s.store.events.query(run_id)


def _decision_memo_id(s: Services, run_id: str) -> str:
    [memo] = [m for m in s.store.list_memos(run_id) if m.kind == "decision"]
    assert "before_delivery" in memo.subject
    return memo.id


def _index(evs: list[Event], pred: object) -> int:
    return next(i for i, e in enumerate(evs) if pred(e))  # type: ignore[operator]


def test_ceo_reads_the_decision_before_the_tester(settings: Settings) -> None:
    services, report = _run(settings, build_demo_llm())
    assert report.status == "finished", report.failure_reason
    run_id = report.run_id
    evs = _evs(services, run_id)
    memo_id = _decision_memo_id(services, run_id)
    read = _index(evs, lambda e: e.type == EventType.MEMO_READ and e.target_id == memo_id)
    assert read < _index(evs, lambda e: e.type == EventType.TEST_STARTED)
    # Nothing was assigned after the decision: no hold, one declaration, one test run.
    assert not [m for m in services.store.list_memos(run_id) if m.subject == HOLD_SUBJECT]
    assert sum(e.type == EventType.RUN_DONE_DECLARED for e in evs) == 1
    assert sum(e.type == EventType.TEST_STARTED for e in evs) == 1


def test_fix_first_decision_holds_delivery_until_ceo_redeclares(settings: Settings) -> None:
    llm = build_demo_llm()
    llm.add("ceo",
            # turn after the before_delivery decision: "fix X first"
            tool_call("send_memo", {"to": "builder", "kind": "task",
                                    "subject": "Fix first: add README.md",
                                    "body": "The meeting decided: add a README before delivery."}),
            text("Asked the builder for the README."),
            # turn on the hold memo
            text("Waiting for the README."),
            # turn on the builder's status memo
            tool_call("declare_done", {"summary": "todo app plus README."}),
            text("Declared done again."))
    llm.add("builder",
            tool_call("write_file", {"path": "README.md", "content": "# todo\n"}),
            tool_call("send_memo", {"to": "ceo", "kind": "status", "subject": "README added",
                                    "body": "README.md is in the workspace."}),
            text("Added the README."))
    services, report = _run(settings, llm)
    assert report.status == "finished", report.failure_reason
    assert report.verdict is not None and report.verdict.passed
    run_id = report.run_id
    evs = _evs(services, run_id)
    ceo = next(a for a in services.store.list_agents(run_id) if a.role == "ceo")
    memo_id = _decision_memo_id(services, run_id)
    [hold] = [m for m in services.store.list_memos(run_id) if m.subject == HOLD_SUBJECT]
    assert hold.from_id == "system" and hold.to_id == ceo.id and hold.kind == "status"

    declared = [i for i, e in enumerate(evs) if e.type == EventType.RUN_DONE_DECLARED]
    assert len(declared) == 2
    meeting = _index(evs, lambda e: e.type == EventType.MEETING_STARTED)
    read = _index(evs, lambda e: e.type == EventType.MEMO_READ and e.target_id == memo_id)
    fix = _index(evs, lambda e: e.type == EventType.MEMO_SENT and e.actor_id == ceo.id
                 and e.payload.get("subject") == "Fix first: add README.md")
    held = _index(evs, lambda e: e.type == EventType.MEMO_SENT
                  and e.payload.get("memo_id") == hold.id)
    readme = _index(evs, lambda e: e.type == EventType.ARTIFACT_WRITTEN
                    and e.payload.get("path") == "README.md")
    tested = _index(evs, lambda e: e.type == EventType.TEST_STARTED)
    assert declared[0] < meeting < read < fix < held < readme < declared[1] < tested
    # once per run: one meeting, one test run
    assert sum(e.type == EventType.MEETING_STARTED for e in evs) == 1
    assert sum(e.type == EventType.TEST_STARTED for e in evs) == 1
    assert "README.md" in services.workspaces.get(run_id).list_files()
