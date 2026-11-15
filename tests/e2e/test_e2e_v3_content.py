"""V3 end-to-end: the content studio demo ("Create a content studio plan: 3 short-video
scripts and a posting schedule for a football-analytics channel") on REAL components
(SQLite store, governance, LangGraph runtime, roles, tools, workspace) with the scripted
content demo LLM and `--template auto`. Part D V3 demo.

The final verdict needs the V3 rubric tester (stream S2: `submit_scores`); until it merges
the V1 tester runs pytest on a workspace with no tests, so
test_content_demo_rubric_verdict_passes fails in the S3 worktree.
"""

from __future__ import annotations

from aicorp.config import Settings
from aicorp.demo import (
    CONTENT_DEMO_GOAL,
    DEMO_GOAL,
    build_content_demo_llm,
    build_demo_llm,
)
from aicorp.demo.content_script import DELIVERABLES, RUBRIC, SCHEDULE_DONE_SUBJECT
from aicorp.models.events import Event, EventType
from aicorp.runtime.company import Company, RunReport
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.services import Services, build_services

CONTENT_SEATS = {"script_writer", "video_editor", "social_manager"}


def _run(settings: Settings, llm: FakeLLM, goal: str) -> tuple[Services, RunReport, RunReport]:
    services = build_services(settings, llm=llm)
    company = Company(services)
    try:
        started = company.start(goal, template="auto")
        assert started.awaiting_approval and started.proposal is not None
        report = company.approve(started.run_id)
    finally:
        company.close()
    return services, started, report


def _events(services: Services, run_id: str, t: EventType) -> list[Event]:
    return services.store.events.query(run_id, types=[t])


def test_content_demo_company(settings: Settings) -> None:
    services, started, _ = _run(settings, build_content_demo_llm(), CONTENT_DEMO_GOAL)
    run_id = started.run_id
    store = services.store

    # the CEO picked the content studio (event first, before the proposal)
    [selected] = _events(services, run_id, EventType.ORG_TEMPLATE_SELECTED)
    assert selected.payload["template"] == "content_studio"
    assert selected.payload["reason"]
    assert store.get_run(run_id).template == "content_studio"
    [proposed] = _events(services, run_id, EventType.ORG_PROPOSED)
    assert (selected.seq or 0) < (proposed.seq or 0)

    # the proposed org is the content team, with the rubric shown at approval
    assert started.proposal is not None
    assert {r.role for r in started.proposal.roles} == CONTENT_SEATS
    assert started.proposal.rubric == RUBRIC
    agents = {a.name: a for a in store.list_agents(run_id)}
    assert CONTENT_SEATS <= set(agents)
    assert not {"planner", "builder", "fixer"} & set(agents)
    assert {agents[s].team for s in CONTENT_SEATS} == {"content"}
    assert agents["tester"].protected and agents["tester"].parent_id is None

    # the workspace has the markdown deliverables, written by the right seats
    files = set(services.workspaces.get(run_id).list_files())
    assert set(DELIVERABLES) <= files
    ws = services.workspaces.get(run_id)
    assert "Hook (0-3s)" in ws.read_text("scripts/01.md")
    assert "| Platform |" in ws.read_text("schedule.md")
    writes = [e for e in _events(services, run_id, EventType.TOOL_CALL)
              if e.payload.get("tool") == "write_file" and e.payload.get("ok")]
    author = {a.id: a.name for a in agents.values()}
    by_seat = {author[e.actor_id] for e in writes}
    assert CONTENT_SEATS <= by_seat

    # every seat memoed the CEO; the CEO declared done after the schedule was in
    ceo_id = agents["ceo"].id
    to_ceo = [e for e in _events(services, run_id, EventType.MEMO_SENT)
              if e.target_id == ceo_id and e.payload.get("kind") == "status"]
    assert {author.get(e.actor_id) for e in to_ceo} >= CONTENT_SEATS
    [last] = [e for e in to_ceo if e.payload.get("subject") == SCHEDULE_DONE_SUBJECT]
    done = _events(services, run_id, EventType.RUN_DONE_DECLARED)
    assert done and done[0].actor_id == ceo_id
    assert (last.seq or 0) < (done[0].seq or 0)
    verdicts = _events(services, run_id, EventType.TEST_VERDICT)
    assert verdicts, "the tester ran after the CEO declared done"
    assert (done[0].seq or 0) < (verdicts[0].seq or 0)


def test_content_demo_rubric_verdict_passes(settings: Settings) -> None:
    """Needs stream S2's rubric tester (submit_scores); fails until it merges."""
    _, _, report = _run(settings, build_content_demo_llm(), CONTENT_DEMO_GOAL)
    assert report.status == "finished", report.failure_reason
    assert report.verdict is not None and report.verdict.passed
    assert report.verdict.kind == "rubric"
    assert set(report.verdict.scores) == set(RUBRIC)


def test_same_engine_code_prompt_gets_the_code_team(settings: Settings) -> None:
    """With --template auto and no content choice the CEO falls back to code_company:
    a different team from the content demo."""
    services, started, _ = _run(settings, build_demo_llm(), DEMO_GOAL)
    [selected] = _events(services, started.run_id, EventType.ORG_TEMPLATE_SELECTED)
    assert selected.payload["template"] == "code_company"
    assert started.proposal is not None
    assert {r.role for r in started.proposal.roles} == {"planner", "builder", "fixer"}
    assert not CONTENT_SEATS & {a.name for a in services.store.list_agents(started.run_id)}
