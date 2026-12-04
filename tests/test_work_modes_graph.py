"""Work modes through the REAL graph (fake LLM): projects in versions and tasks runs."""

from __future__ import annotations

from aicorp.config import Settings
from aicorp.demo.versions_script import VERSIONS_DEMO_GOAL, build_versions_demo_llm
from aicorp.errors import AicorpError
from aicorp.models.events import EventType
from aicorp.runtime.company import Company, RunReport
from aicorp.services import Services, build_services


def _versions_company(settings: Settings, *, skip_planning: bool = False
                      ) -> tuple[Services, Company]:
    services = build_services(settings, llm=build_versions_demo_llm(skip_planning=skip_planning))
    return services, Company(services)


def _to_v1_review(settings: Settings) -> tuple[Services, Company, RunReport]:
    services, company = _versions_company(settings)
    started = company.start(VERSIONS_DEMO_GOAL, mode="project", style="versions")
    assert started.awaiting_approval, started.failure_reason
    assert started.proposal is not None and len(started.proposal.versions) == 2
    report = company.approve(started.run_id)
    return services, company, report


def _types(s: Services, run_id: str, *types: EventType) -> list:
    return s.store.events.query(run_id, types=list(types) or None)


def test_versions_pauses_after_v1(settings: Settings) -> None:
    services, _, report = _to_v1_review(settings)
    assert report.status == "running", report.failure_reason
    assert report.pending is not None and report.pending["kind"] == "version_review"
    p = report.pending
    assert (p["index"], p["total"], p["name"], p["next_name"]) == (0, 2, "Basic", "Full")
    assert "Version 1" in p["summary"]
    assert report.verdict is not None and report.verdict.passed
    [passed] = _types(services, report.run_id, EventType.STAGE_PASSED)
    assert passed.payload["index"] == 0
    prepared = _types(services, report.run_id, EventType.TEST_PREPARED)
    assert [e.payload.get("stage") for e in prepared] == [0]
    assert all(v.startswith("acceptance_tests/v1/") for v in prepared[0].payload["visible"]
               ) and prepared[0].payload["visible"] or prepared[0].payload["hidden_count"]


def test_versions_continue_then_finish(settings: Settings) -> None:
    services, _, report = _to_v1_review(settings)
    run_id = report.run_id
    # The owner's click arrives in a fresh process (the API builds new Services per action).
    _, company2 = _versions_company(settings, skip_planning=True)
    final = company2.respond(run_id, {"continue": True, "note": "Make done print a tick"})
    assert final.status == "finished", final.failure_reason
    assert final.pending is None and final.verdict is not None and final.verdict.passed
    stages = [e.payload["index"] for e in _types(services, run_id, EventType.STAGE_STARTED)]
    assert stages == [0, 1]
    prepared = [e.payload.get("stage") for e in _types(services, run_id, EventType.TEST_PREPARED)]
    assert prepared == [0, 1]
    brief = [m for m in services.store.list_memos(run_id) if m.subject.startswith(
        "Build version 2")]
    assert len(brief) == 1 and "Make done print a tick" in brief[0].body
    replies = [e.payload for e in _types(services, run_id, EventType.HUMAN_REPLY)
               if e.payload.get("kind") == "version_review"]
    assert replies == [{"kind": "version_review", "index": 0, "continue": True,
                        "note": "Make done print a tick"}]
    # The last version's verdict ran both versions' acceptance suites.
    last = _types(services, run_id, EventType.TEST_VERDICT)[-1]
    assert last.payload["passed"] is True


def test_versions_stop_after_v1(settings: Settings) -> None:
    services, company, report = _to_v1_review(settings)
    final = company.respond(report.run_id, {"continue": False})
    assert final.status == "finished"
    assert services.store.get_run(report.run_id).failure_reason == "stopped_after_version_1"
    assert len(_types(services, report.run_id, EventType.STAGE_STARTED)) == 1
    try:
        company.respond(report.run_id, {"continue": True})
    except AicorpError:
        pass
    else:
        raise AssertionError("a finished run must not accept a second answer")


def test_versions_kill_at_review(settings: Settings) -> None:
    services, company, report = _to_v1_review(settings)
    services.killswitch.engage(report.run_id, reason="owner pressed kill")
    final = company.respond(report.run_id, {"continue": True})
    assert final.status == "halted"
    assert len(_types(services, report.run_id, EventType.STAGE_STARTED)) == 1


# ---- tasks mode -------------------------------------------------------------------------------

from aicorp.demo.tasks_script import TASKS_DEMO_GOAL, build_tasks_demo_llm  # noqa: E402
from aicorp.runtime import tasks as tasks_mod  # noqa: E402


def _tasks_company(settings: Settings, *, skip_planning: bool = False
                   ) -> tuple[Services, Company]:
    services = build_services(settings, llm=build_tasks_demo_llm(skip_planning=skip_planning))
    return services, Company(services)


def _to_tasks_review(settings: Settings) -> tuple[Services, Company, RunReport]:
    services, company = _tasks_company(settings)
    started = company.start(TASKS_DEMO_GOAL, mode="tasks")
    assert started.awaiting_approval, started.failure_reason
    assert started.proposal is not None and len(started.proposal.tasks) == 3
    return services, company, company.approve(started.run_id)


def test_tasks_all_finish_then_review(settings: Settings) -> None:
    services, _, report = _to_tasks_review(settings)
    run_id = report.run_id
    assert report.status == "running", report.failure_reason
    assert report.pending is not None and report.pending["kind"] == "tasks_review"
    assert (report.pending["passed"], report.pending["failed"]) == (3, 0)
    board = {t.id: t for t in tasks_mod.board(services, run_id)}
    assert {t.status for t in board.values()} == {"passed"}
    assert {t.assignee_name for t in board.values()} == {"builder-1", "builder-2"}
    # Each task was prepared and tested on its own.
    prepared = {e.payload["task_id"] for e in _types(services, run_id, EventType.TEST_PREPARED)}
    assert prepared == {"T1", "T2", "T3"}
    # The CEO never had declare_done; builders had task_done.
    ceo = next(a for a in services.store.list_agents(run_id) if a.role == "ceo")
    assert "declare_done" not in ceo.tools and "assign_task" in ceo.tools


def test_tasks_failure_goes_back_and_passes(settings: Settings) -> None:
    services, _, report = _to_tasks_review(settings)
    verdicts = [e.payload for e in _types(services, report.run_id, EventType.TASK_VERDICT)
                if e.payload["task_id"] == "T3"]
    assert [v["passed"] for v in verdicts] == [False, True]
    fix = [m for m in services.store.list_memos(report.run_id)
           if m.subject.startswith("Task T3 failed its test")]
    assert len(fix) == 1


def test_tasks_tested_in_parallel_with_building(settings: Settings) -> None:
    """A task is tested while other agents still work: some task.verdict comes before the
    last task.done."""
    services, _, report = _to_tasks_review(settings)
    evs = _types(services, report.run_id, EventType.TASK_DONE, EventType.TASK_VERDICT)
    first_verdict = next(i for i, e in enumerate(evs) if e.type == EventType.TASK_VERDICT)
    last_done = max(i for i, e in enumerate(evs) if e.type == EventType.TASK_DONE)
    assert first_verdict < last_done


def test_tasks_add_more_at_review_then_finish(settings: Settings) -> None:
    services, _, report = _to_tasks_review(settings)
    run_id = report.run_id
    _, company2 = _tasks_company(settings, skip_planning=True)
    again = company2.respond(run_id, {"add": "Write a greeting module"})
    assert again.pending is not None and again.pending["kind"] == "tasks_review", again
    assert (again.pending["passed"], again.pending["failed"]) == (4, 0)
    assert [t.title for t in tasks_mod.board(services, run_id)][-1] == "Write a greeting module"
    _, company3 = _tasks_company(settings, skip_planning=True)
    final = company3.respond(run_id, {"finish": True})
    assert final.status == "finished" and final.pending is None


def test_task_failed_after_a_pass_is_ignored(settings: Settings) -> None:
    services, company, report = _to_tasks_review(settings)
    # A late task.failed cannot undo a pass: the board stays passed and the run finishes.
    for t in tasks_mod.board(services, report.run_id):
        services.store.events.emit(report.run_id, EventType.TASK_FAILED, "system",
                                   payload={"task_id": t.id, "reason": "test"})
    final = company.respond(report.run_id, {"finish": True})
    assert final.status == "finished"
