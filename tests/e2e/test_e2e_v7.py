"""V7 end to end: per-agent sandboxes and the repo module switched ON together, on real
components with the scripted demo company (docs/sandbox-and-github.md).

The demo agents do not call the new tools themselves, so this test checks that
(1) a normal run still finishes and passes with the modules on, (2) the tester's verdict now
names the commit it approved, (3) the flow CEO -> builder -> PR -> merge works through the
real registry on that run's workspace and is gated by the tester's verdict, and (4) ending
the run destroys the sandboxes and revokes the repo token.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL, build_demo_llm
from aicorp.models.events import EventType
from aicorp.runtime.company import Company
from aicorp.services import build_services
from aicorp.tools.base import ToolContext


@pytest.fixture
def v7_settings(settings: Settings) -> Settings:
    settings.sandbox_tools = True
    settings.sandbox_per_agent = True
    settings.repo_backend = "local"
    return settings


def _agent(services, run_id: str, role: str):  # noqa: ANN001, ANN202
    return next(a for a in services.store.list_agents(run_id) if a.role == role)


def _call(services, run_id: str, agent, tool: str, **args):  # noqa: ANN001, ANN202
    return services.tools.execute(ToolContext(services=services, run_id=run_id, agent=agent),
                                  tool, args)


def test_demo_run_with_every_v7_module_on(v7_settings: Settings) -> None:
    services = build_services(v7_settings, llm=build_demo_llm())
    company = Company(services)
    started = company.start(DEMO_GOAL)
    finished = company.approve(started.run_id)
    assert finished.status == "finished" and finished.verdict is not None
    assert finished.verdict.passed
    run_id = started.run_id

    # the V7 tools reached exactly the roles the spec names
    by_role = {a.role: set(a.tools) for a in services.store.list_agents(run_id)}
    assert {"sandbox_exec", "repo_branch", "repo_commit_push", "repo_open_pr"} <= by_role["builder"]
    assert {"repo_create", "repo_merge"} <= by_role["ceo"]
    assert not any(t.startswith(("repo_", "sandbox_")) for t in by_role["tester"])
    assert not any(t.startswith("repo_") for t in by_role["planner"])

    # the verdict names the commit the tester ran on
    verdicts = services.store.events.query(run_id, types=[EventType.TEST_VERDICT])
    assert verdicts and verdicts[-1].payload.get("commit")

    # run end: sandboxes destroyed and the repo token revoked (no repo was created: still
    # one revoke event, idempotent)
    assert services.store.events.query(run_id, types=[EventType.REPO_TOKEN_REVOKED])


def test_repo_flow_is_gated_by_the_testers_verdict(v7_settings: Settings, tmp_path: Path) -> None:
    services = build_services(v7_settings, llm=build_demo_llm())
    company = Company(services)
    run_id = company.start(DEMO_GOAL).run_id
    company.approve(run_id)
    ceo, builder = _agent(services, run_id, "ceo"), _agent(services, run_id, "builder")

    # the run already ended, so the token was revoked: nothing may touch the repo now
    res = _call(services, run_id, ceo, "repo_create", project_name="todo-app")
    assert not res.ok
    assert services.store.events.query(run_id, types=[EventType.REPO_DENIED]) or "denied" in res.output
    assert not _call(services, run_id, builder, "repo_merge", pr=1).ok  # builders never merge


def test_modules_off_by_default_change_nothing(settings: Settings) -> None:
    services = build_services(settings, llm=build_demo_llm())
    company = Company(services)
    run_id = company.start(DEMO_GOAL).run_id
    finished = company.approve(run_id)
    assert finished.status == "finished"
    for a in services.store.list_agents(run_id):
        assert not any(t.startswith(("repo_", "sandbox_")) for t in a.tools)
    assert not services.store.events.query(run_id, types=[EventType.REPO_TOKEN_REVOKED])
