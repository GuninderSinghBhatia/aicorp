"""Software factory end to end (fake LLM): three tasks on branches, a question to the
CEO, a rejected review, a merge conflict the fixer resolves, the final test on main."""

from __future__ import annotations

from aicorp.cli import services_for
from aicorp.config import Settings
from aicorp.demo.factory_script import FACTORY_DEMO_GOAL, RESOLVED
from aicorp.models.events import EventType
from aicorp.runtime import factory
from aicorp.runtime import tasks as tasks_mod
from aicorp.runtime.company import Company


def test_factory_demo_end_to_end(settings: Settings) -> None:
    settings.factory = "on"
    s = services_for(settings, fake=True)
    company = Company(s)
    try:
        started = company.start(FACTORY_DEMO_GOAL)
        assert started.awaiting_approval
        report = company.approve(started.run_id)
    finally:
        company.close()
    rid = started.run_id
    ev = lambda t: s.store.events.query(rid, types=[t])  # noqa: E731
    assert factory.is_factory(s, rid)
    assert report.status == "finished", report.failure_reason

    merged = [e.payload["task_id"] for e in ev(EventType.TASK_MERGED)]
    assert sorted(merged) == ["T1", "T2", "T3"] and merged[0] == "T1"
    assert merged.index("T3") < merged.index("T2")  # T3 first, so T2 conflicts
    assert [e.payload["task_id"] for e in ev(EventType.TASK_CONFLICT)] == ["T2"]
    rejected = [e.payload["task_id"] for e in ev(EventType.TASK_REVIEWED)
                if not e.payload["approved"]]
    assert rejected == ["T2"]
    assert any(e.payload["task_id"] == "T3" for e in ev(EventType.TASK_SPEC_UPDATED))
    assert all(t.status == "passed" for t in tasks_mod.board(s, rid))

    schemas = {e.payload["schema"] for e in ev(EventType.HANDOFF)}
    assert schemas >= {"TaskHandoff", "TestReport", "Review", "MergeReport", "SpecGap"}

    main = s.workspaces.get(rid)
    assert main.current_branch() == "main"
    assert (main.root / "app" / "registry.py").read_text() == RESOLVED
    assert '"""' in (main.root / "app" / "add.py").read_text()
    assert not list((settings.home / "worktrees" / rid).glob("T*"))  # removed after merge

    verdicts = ev(EventType.TEST_VERDICT)
    assert verdicts and verdicts[-1].payload["passed"]
    view = factory.view(s, rid)
    assert view["totals"]["passed"] == 3 and view["totals"]["reviews_rejected"] == 1
