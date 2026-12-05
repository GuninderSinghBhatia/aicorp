"""Software factory through the real graph: the factory switch and planning (Task 2),
auto-assign (Task 4) and the Factory API (Task 12)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from aicorp.config import ModelPrice, Settings
from aicorp.models.budget import Usage
from aicorp.models.events import EventType
from aicorp.runtime import factory, llm_router
from aicorp.runtime import tasks as tasks_mod
from aicorp.runtime.company import Company
from aicorp.runtime.llm import LLMResponse
from aicorp.services import build_services

LADDER = ["t:low", "t:mid", "t:top"]


def _triage(size: str) -> dict[str, Any]:
    return {"size": size, "reason": "r",
            "brief": {"summary": "A habit tracker.", "stack": "Python", "features": ["add"],
                      "quality_bar": [], "acceptance_criteria": ["works"]}}


PROPOSAL = {
    "roles": [{"name": "builder-1", "role": "builder", "team": "engineering",
               "system_prompt": "Build.", "tools": ["write_file", "read_file"],
               "budget_usd": 1.0}],
    "spec": "A small package.", "acceptance_criteria": ["it works"],
    "tasks": [
        {"title": "setup", "spec": "package skeleton", "acceptance_criteria": ["imports"],
         "files": ["pyproject.toml", "src/app/__init__.py"]},
        {"title": "core", "spec": "core logic", "acceptance_criteria": ["adds"],
         "depends_on": ["T1"], "files": ["src/app/core.py"]},
        {"title": "cli", "spec": "command line", "acceptance_criteria": ["runs"],
         "depends_on": ["T1"], "files": ["src/app/cli.py"]},
    ],
}


class _Scripted:
    def __init__(self, replies: dict[str, Any]) -> None:
        self.replies = replies
        self.prompts: dict[str, list[str]] = {}

    def call(self, agent, messages, tools):  # noqa: ANN001, ANN201
        names = [t.get("function", t)["name"] for t in tools]
        for name in names:
            self.prompts.setdefault(name, []).append("\n".join(str(m.content) for m in messages))
            if name in self.replies:
                return LLMResponse(message=AIMessage(content="", tool_calls=[{
                    "name": name, "args": self.replies[name], "id": "c1", "type": "tool_call"}]),
                    usage=Usage(tokens_in=100, tokens_out=50), model=agent.model)
        return LLMResponse(message=AIMessage(content="ok"),
                           usage=Usage(tokens_in=100, tokens_out=50), model=agent.model)


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    s = Settings(home=tmp_path / "home", routing_ladders=[LADDER], **kw)
    for m, p in (("t:low", 1), ("t:mid", 10), ("t:top", 100)):
        s.prices[m] = ModelPrice(input_per_mtok=p, output_per_mtok=p)
    s.role_models.update({"ceo": "t:top", "tester": "t:top", "default": "t:low"})
    s.builder_engine = "classic"
    s.ensure_dirs()
    return s


def _start(tmp_path: Path, size: str, **kw: Any) -> tuple[Any, Any, _Scripted]:
    llm = _Scripted({llm_router.TRIAGE_TOOL: _triage(size), "propose_org": PROPOSAL})
    svc = build_services(_settings(tmp_path, **kw), llm=llm)
    company = Company(svc)
    try:
        report = company.start("A habit tracker with accounts", budget_usd=10.0, **(
            {} if size == "small" else {}))
    finally:
        company.close()
    return svc, report, llm


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    llm_router._reset()


def test_small_run_is_not_factory(tmp_path: Path) -> None:
    svc, report, _ = _start(tmp_path, "small")
    assert not factory.is_factory(svc, report.run_id)
    assert not svc.store.events.query(report.run_id, types=[EventType.RUN_FACTORY])


def test_medium_run_is_factory(tmp_path: Path) -> None:
    svc, report, llm = _start(tmp_path, "medium")
    rid = report.run_id
    assert factory.is_factory(svc, rid)
    [ev] = svc.store.events.query(rid, types=[EventType.RUN_FACTORY])
    assert ev.payload["size"] == "medium"
    plan_prompt = llm.prompts["propose_org"][0]
    assert "depends_on" in plan_prompt and "Tasks that share files" in plan_prompt
    assert report.awaiting_approval and report.proposal is not None
    assert [t.depends_on for t in report.proposal.tasks] == [[], ["T1"], ["T1"]]


def test_factory_off_keeps_classic_flow(tmp_path: Path) -> None:
    svc, report, _ = _start(tmp_path, "medium", factory="off")
    assert not factory.is_factory(svc, report.run_id)


def test_approved_factory_run_puts_tasks_on_board(tmp_path: Path) -> None:
    svc, report, _ = _start(tmp_path, "medium")
    company = Company(svc)
    try:
        company.approve(report.run_id)
    finally:
        company.close()
    board = tasks_mod.board(svc, report.run_id)
    assert [t.id for t in board] == ["T1", "T2", "T3"]
    assert all(t.factory for t in board)
    assert board[1].files == ["src/app/core.py"]
    assert tasks_mod.max_attempts(svc, report.run_id) == 3  # 1 + factory_max_fixes
    ceo = next(a for a in svc.store.list_agents(report.run_id) if a.role == "ceo")
    assert "declare_done" not in ceo.tools


def test_decide_rules(tmp_path: Path) -> None:
    from aicorp.runtime.modes import WorkMode

    svc = build_services(_settings(tmp_path))
    project, tasks_, versions = (WorkMode(), WorkMode(mode="tasks"),
                                 WorkMode(mode="project", style="versions"))
    assert factory.decide(svc, "medium", project) is True
    assert factory.decide(svc, "large", project) is True
    assert factory.decide(svc, "small", project) is False
    assert factory.decide(svc, None, project) is False
    assert factory.decide(svc, "large", versions) is False
    assert factory.decide(svc, "large", tasks_) is False
    svc.settings.factory = "on"
    assert factory.decide(svc, None, project) is True
    assert factory.decide(svc, "small", project) is True
    assert factory.decide(svc, None, versions) is False
    svc.settings.factory = "off"
    assert factory.decide(svc, "large", project) is False


# -- Task 12: the Factory API --

def test_factory_api_shape(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from aicorp.api.app import create_app
    from aicorp.api.runner import ThreadRunController

    svc, report, _ = _start(tmp_path, "medium")
    rid = report.run_id
    company = Company(svc)
    try:
        company.approve(rid)
    finally:
        company.close()
    settings = svc.settings
    ctl = ThreadRunController(settings, fake=True)
    client = TestClient(create_app(settings, fake=True, controller=ctl),
                        base_url="http://127.0.0.1")
    r = client.get(f"/api/runs/{rid}/factory")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["factory"] is True
    assert data["pool"]["max"] == 3 and isinstance(data["pool"]["busy"], int)
    t1, t2, _t3 = data["tasks"]
    assert set(t1) >= {"id", "title", "status", "depends_on", "files", "assignee_name",
                       "attempts", "max_attempts", "branch", "blocked", "reviews",
                       "merged_sha", "pr_number", "pr_url", "escalations", "tags", "cost_usd"}
    assert t1["branch"] == "task/T1"
    assert t2["depends_on"] == ["T1"] and t2["blocked"] == "waiting for T1"
    assert set(data["totals"]) == {"todo", "in_progress", "passed", "failed", "retries",
                                   "reviews_rejected", "escalations", "cost_usd"}
    assert client.get("/api/runs/nope/factory").status_code == 404


def test_factory_view_costs_follow_the_assignee(tmp_path: Path) -> None:
    svc, report, _ = _start(tmp_path, "medium")
    rid = report.run_id
    company = Company(svc)
    try:
        company.approve(rid)
    finally:
        company.close()
    view = factory.view(svc, rid)
    busy = [t for t in view["tasks"] if t["assignee_name"]]
    assert view["totals"]["cost_usd"] == round(sum(t["cost_usd"] for t in view["tasks"]), 6)
    assert all(t["cost_usd"] >= 0 for t in busy)
