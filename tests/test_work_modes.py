"""Work modes (docs/superpowers/specs/2026-12-04-work-modes-design.md): run mode, stages,
proposal checks and the planning prompt."""

from __future__ import annotations

import pytest

from aicorp.config import Settings
from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM, OrgProposal, RoleProposal, TaskPlan, VersionPlan
from aicorp.models.run import Run
from aicorp.roles import ceo as ceo_role
from aicorp.runtime import modes
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.services import Services, build_services


def _services(settings: Settings) -> Services:
    return build_services(settings, llm=FakeLLM())


def _versions() -> list[VersionPlan]:
    return [
        VersionPlan(name="Basic", goal="add and list", spec="v1 spec",
                    acceptance_criteria=["add works", "list works"]),
        VersionPlan(name="Full", goal="plus done", spec="v2 spec",
                    acceptance_criteria=["done works"]),
    ]


def _proposal(**kw) -> OrgProposal:
    base = dict(roles=[RoleProposal(name="builder", role="builder", team="eng",
                                    system_prompt="b", tools=[], budget_usd=0.1)],
                spec="whole", acceptance_criteria=["all"])
    return OrgProposal(**{**base, **kw})


def test_work_mode_default(settings: Settings) -> None:
    s = _services(settings)
    run = s.store.create_run(Run(goal="g", company_budget_usd=1.0))
    assert modes.work_mode(s, run.id) == modes.WorkMode(mode="project", style="one_shot")


def test_work_mode_from_event(settings: Settings) -> None:
    s = _services(settings)
    run = s.store.create_run(Run(goal="g", company_budget_usd=1.0))
    modes.record_mode(s, run.id, modes.WorkMode(mode="project", style="versions"))
    assert modes.work_mode(s, run.id).style == "versions"
    modes.record_mode(s, run.id, modes.WorkMode(mode="tasks", style="versions"))
    # tasks ignores style; the first record wins (idempotent on resume)
    assert modes.work_mode(s, run.id) == modes.WorkMode(mode="project", style="versions")


def test_tasks_mode_normalises_style() -> None:
    assert modes.WorkMode(mode="tasks", style="versions").normalised().style == "one_shot"


def test_stage_proposal_accumulates_criteria(settings: Settings) -> None:
    s = _services(settings)
    run = s.store.create_run(Run(goal="g", company_budget_usd=1.0))
    modes.record_mode(s, run.id, modes.WorkMode(mode="project", style="versions"))
    s.store.approve_org(run.id, _proposal(versions=_versions()), actor_id="owner")
    assert modes.current_stage(s, run.id) == 0
    p0 = modes.stage_proposal(s, run.id)
    assert p0.spec.startswith("Version 1 of 2 (Basic)") and p0.spec.endswith("v1 spec")
    assert p0.acceptance_criteria == ["add works", "list works"]
    s.store.events.emit(run.id, EventType.STAGE_STARTED, SYSTEM,
                        payload={"index": 1, "name": "Full"})
    assert modes.current_stage(s, run.id) == 1
    p1 = modes.stage_proposal(s, run.id)
    assert p1.spec.startswith("Version 2 of 2 (Full)") and p1.spec.endswith("v2 spec")
    assert p1.acceptance_criteria == ["add works", "list works", "done works"]


def test_stage_proposal_one_shot_unchanged(settings: Settings) -> None:
    s = _services(settings)
    run = s.store.create_run(Run(goal="g", company_budget_usd=1.0))
    s.store.approve_org(run.id, _proposal(), actor_id="owner")
    assert modes.stage_proposal(s, run.id).spec == "whole"


@pytest.mark.parametrize("n,ok", [(1, False), (2, True), (4, True), (5, False)])
def test_check_mode_proposal_versions_bounds(n: int, ok: bool) -> None:
    vs = [VersionPlan(name=f"v{i}", goal="g", spec="s", acceptance_criteria=["c"])
          for i in range(n)]
    p = _proposal(versions=vs)
    if ok:
        ceo_role.check_mode_proposal(p, "project", "versions")
    else:
        with pytest.raises(ValueError):
            ceo_role.check_mode_proposal(p, "project", "versions")


def test_check_mode_proposal_tasks_needs_tasks() -> None:
    with pytest.raises(ValueError):
        ceo_role.check_mode_proposal(_proposal(), "tasks", "one_shot")
    ceo_role.check_mode_proposal(
        _proposal(tasks=[TaskPlan(title="t", spec="s", acceptance_criteria=["c"])]),
        "tasks", "one_shot")
    ceo_role.check_mode_proposal(_proposal(), "project", "one_shot")  # nothing required


def test_plan_prompt_mentions_mode() -> None:
    template = ceo_role.load_template("code_company")
    one = "\n".join(str(m.content) for m in ceo_role.build_plan_messages("g", template))
    ver = "\n".join(str(m.content) for m in ceo_role.build_plan_messages(
        "g", template, mode="project", style="versions"))
    tasks = "\n".join(str(m.content) for m in ceo_role.build_plan_messages(
        "g", template, mode="tasks"))
    assert "roadmap" not in one and "one task per" not in one.lower()
    assert "roadmap" in ver and "versions" in ver
    assert "tasks" in tasks and "one task per" in tasks.lower()
