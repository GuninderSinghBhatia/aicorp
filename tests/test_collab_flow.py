"""S3 Collaboration (V2): the spec-gap flow end to end on real components (SQLite store,
governance, LangGraph runtime, tools, workspace) with the scripted V2 demo company.

These pass with or without the Hiring/HR streams merged: when `hire` is unavailable or
refused the scripted builder writes the tests itself. The second test swaps in a minimal
stand-in `hire` tool so the intern path is exercised now; the real one is covered by
tests/e2e/test_e2e_v2.py.
"""

from __future__ import annotations

from pathlib import Path

from aicorp.config import Settings
from aicorp.demo.v2_script import (
    INTERN_NAME,
    SPEC_GAP_SUBJECT,
    V2_DEMO_GOAL,
    build_v2_demo_llm,
)
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec, HireRequest
from aicorp.runtime.company import Company
from aicorp.services import Services, build_services
from aicorp.tools.base import ToolContext, ToolSpec
from aicorp.tools.registry import ALL_TOOLS, DefaultToolRegistry


def _run(services: Services) -> tuple[Company, str]:
    company = Company(services)
    started = company.start(V2_DEMO_GOAL)
    assert started.awaiting_approval
    report = company.approve(started.run_id)
    assert report.status == "finished", report.failure_reason
    assert report.verdict is not None and report.verdict.passed and report.verdict.exit_code == 0
    return company, report.run_id


def _memos(services: Services, run_id: str) -> tuple[dict[str, str], list[Memo]]:
    names = {a.id: a.name for a in services.store.list_agents(run_id)}
    return names, services.store.list_memos(run_id)


def test_spec_gap_flow_end_to_end(settings: Settings) -> None:
    services = build_services(settings, llm=build_v2_demo_llm())
    company, run_id = _run(services)
    names, memos = _memos(services, run_id)

    [gap] = [m for m in memos if m.kind == "spec_gap"]
    assert names[gap.from_id] == "builder" and names[gap.to_id] == "planner"
    assert gap.requires_response and gap.subject == SPEC_GAP_SUBJECT
    [answer] = [m for m in memos if m.kind == "answer"]
    assert names[answer.from_id] == "planner" and names[answer.to_id] == "builder"
    assert answer.thread_id == gap.thread_id
    # the builder continued after the answer: its status memo to the CEO came later
    status = next(m for m in memos if m.kind == "status" and names[m.from_id] == "builder")
    assert status.created_at > answer.created_at
    assert gap.read_at is not None and answer.read_at is not None

    # refs were resolved to artifact ids: the answer points at the UPDATED SPEC.md
    spec_versions = [a for a in services.store.list_artifacts(run_id) if a.path == "SPEC.md"]
    assert len(spec_versions) == 2
    assert gap.artifact_refs == [spec_versions[0].id]
    assert answer.artifact_refs == [spec_versions[1].id]
    ws = Path(company.report(run_id).workspace)
    assert "Duplicate URLs" in (ws / "SPEC.md").read_text(encoding="utf-8")

    # memo.sent events carry the thread for both
    sent = services.store.events.query(run_id, types=[EventType.MEMO_SENT])
    threads = {e.payload["memo_id"]: e.payload["thread_id"] for e in sent}
    assert threads[gap.id] == threads[answer.id] == gap.thread_id
    company.close()


# ---- intern path with a stand-in hire tool ----------------------------------------------


def _stand_in_hire(ctx: ToolContext, req: HireRequest) -> str:
    """Minimal hire honouring the HiringPolicy.hire effects (carve-out, agent.hired, first
    task memo); no denial rules. Stands in until the Hiring stream merges."""
    store = ctx.services.store
    me = store.get_agent(ctx.agent.id)
    store.set_agent_budget(me.id, me.budget_usd - req.budget_usd, actor_id=me.id,
                           reason=f"hire {req.name}")
    child = store.add_agent(AgentSpec(
        run_id=ctx.run_id, name=req.name, role=req.role, team=req.team or me.team,
        parent_id=me.id, reports_to=me.id, system_prompt=req.system_prompt, tools=req.tools,
        model=req.model or ctx.services.settings.model_for_role(req.role),
        budget_usd=req.budget_usd, depth=me.depth + 1,
    ), actor_id=me.id)
    store.send_memo(Memo(run_id=ctx.run_id, kind="task", from_id=me.id, to_id=child.id,
                         subject=req.task_subject, body=req.task_body))
    return child.name


def test_intern_path_with_stand_in_hire(settings: Settings) -> None:
    services = build_services(settings, llm=build_v2_demo_llm())
    hire = ToolSpec(name="hire", description="hire", args_model=HireRequest,
                    handler=_stand_in_hire)
    services.tools = DefaultToolRegistry([*(t for t in ALL_TOOLS if t.name != "hire"), hire])
    # team_agent_specs does not carry can_hire yet; the stand-in does not check it.
    company, run_id = _run(services)
    names, memos = _memos(services, run_id)

    intern = services.store.get_agent_by_name(run_id, INTERN_NAME)
    assert intern is not None and names[intern.parent_id or ""] == "builder"
    # the intern's first task memo, and its report back in the same thread
    task = next(m for m in memos if m.to_id == intern.id and m.kind == "task")
    report = next(m for m in memos if m.from_id == intern.id and m.kind == "status")
    assert names[report.to_id] == "builder" and report.thread_id == task.thread_id
    tests_art = [a for a in services.store.list_artifacts(run_id) if a.path == "test_shortener.py"]
    assert [a.author_id for a in tests_art] == [intern.id]
    assert report.artifact_refs == [tests_art[0].id]
    # the builder wrote the code only after the intern reported
    code = next(a for a in services.store.list_artifacts(run_id) if a.path == "shortener.py")
    assert names[code.author_id] == "builder" and code.created_at > report.created_at
    company.close()
