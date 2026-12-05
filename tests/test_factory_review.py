"""Software factory Tasks 6 and 7: per-task verification (test report, package check)
and specialist reviewers."""

from __future__ import annotations

import json
from pathlib import Path

from aicorp.roles import deps_check


def test_declared_reads_three_formats(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text(
        "# comment\nRequests>=2\nflask_cors==1.0  # web\n-r other.txt\n-e .\n"
        "git+https://x/y.git\nhttps://x/z.whl\n\n", encoding="utf-8")
    (tmp_path / "requirements-dev.txt").write_text("pytest\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "app"\ndependencies = ["httpx[http2]>=0.27", "pydantic"]\n'
        '[project.optional-dependencies]\ndev = ["ruff"]\n', encoding="utf-8")
    (tmp_path / "package.json").write_text(json.dumps({
        "dependencies": {"react": "^19", "@vitejs/plugin-react": "^4", "local": "file:../x"},
        "devDependencies": {"vite": "^6"}}), encoding="utf-8")
    got = deps_check.declared(tmp_path)
    assert got["pypi"] == ["flask-cors", "httpx", "pydantic", "pytest", "requests", "ruff"]
    assert got["npm"] == ["@vitejs/plugin-react", "react", "vite"]


def test_declared_ignores_bad_files(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("not = [toml", encoding="utf-8")
    (tmp_path / "package.json").write_text("{nope", encoding="utf-8")
    assert deps_check.declared(tmp_path) == {"pypi": [], "npm": []}


def test_missing_flags_404_only() -> None:
    seen: list[str] = []

    def fetch(url: str) -> int:
        seen.append(url)
        if "fastapi-magic" in url:
            return 404
        if "flaky" in url:
            raise OSError("network down")
        return 200

    missing, unknown = deps_check.check(
        {"pypi": ["fastapi-magic", "requests", "flaky"], "npm": ["@scope/pkg"]}, fetch=fetch)
    assert missing == ["pypi:fastapi-magic"]
    assert unknown == ["pypi:flaky"]
    assert "https://pypi.org/pypi/fastapi-magic/json" in seen
    assert "https://registry.npmjs.org/@scope%2Fpkg" in seen


# ---- the per-task tester in a factory run ----------------------------------------------

import pytest  # noqa: E402

from aicorp.config import Settings  # noqa: E402
from aicorp.models.events import EventType  # noqa: E402
from aicorp.models.org import SYSTEM, AgentSpec, OrgProposal, RoleProposal, TaskPlan  # noqa: E402
from aicorp.models.run import Run  # noqa: E402
from aicorp.roles import tester as tester_role  # noqa: E402
from aicorp.runtime import factory  # noqa: E402
from aicorp.runtime import tasks as tasks_mod  # noqa: E402
from aicorp.runtime.fake_llm import FakeLLM  # noqa: E402
from aicorp.services import build_services  # noqa: E402
from aicorp.tools.base import ToolContext  # noqa: E402


def factory_run(settings: Settings, llm=None):  # noqa: ANN001, ANN201
    s = build_services(settings, llm=llm or FakeLLM())
    run = s.store.create_run(Run(goal="g", template="code_company", company_budget_usd=20.0))
    s.workspaces.create(run.id)
    factory.mark(s, run.id, "medium")
    proposal = OrgProposal(
        roles=[RoleProposal(name="builder-1", role="builder", team="e", system_prompt="b",
                            tools=[], budget_usd=1.0)],
        spec="s", acceptance_criteria=["c"],
        tasks=[TaskPlan(title="one", spec="do one", acceptance_criteria=["ok"])])
    s.store.approve_org(run.id, proposal, actor_id="owner")

    def agent(name: str, role: str, tools: list[str], **kw) -> AgentSpec:  # noqa: ANN003
        return s.store.add_agent(AgentSpec(
            run_id=run.id, name=name, role=role, team="e", parent_id=None,
            reports_to=kw.get("to", "owner"), system_prompt="x", tools=tools,
            model=settings.model_for_role(role), budget_usd=5.0, depth=1,
            protected=kw.get("protected", False)), actor_id=SYSTEM)

    ceo = agent("ceo", "ceo", ["send_memo", "assign_task", "add_tasks"])
    tester = agent("tester", "tester", [], protected=True)
    b = agent("builder-1", "builder", ["write_file", "task_done", "ask_question"], to=ceo.id)
    tasks_mod.add_proposal_tasks(s, run.id, proposal, actor_id=ceo.id, factory=True)
    factory.auto_assign(s, run.id)
    return s, run.id, ceo, tester, b


def _done(s, rid, b, files: dict[str, str]) -> None:  # noqa: ANN001
    ctx = ToolContext(services=s, run_id=rid, agent=b)
    for path, content in files.items():
        assert s.tools.execute(ctx, "write_file", {"path": path, "content": content}).ok
    assert s.tools.execute(ctx, "task_done", {"task_id": "T1", "summary": "built"}).ok


def test_task_test_fails_on_hallucinated_package(settings: Settings,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps_check, "_default_fetch",
                        lambda timeout_s: lambda url: 404 if "fastapi-magic" in url else 200)
    s, rid, _, _, b = factory_run(settings)
    tester_role.record_task_prepare_failure(s, rid, "T1", "none")
    _done(s, rid, b, {"requirements.txt": "fastapi-magic\nrequests\n", "app.py": "x = 1\n"})
    v = tester_role.run_task_test(s, rid, "T1")
    assert not v.passed
    assert "package does not exist: pypi:fastapi-magic" in v.failures


def test_task_test_emits_test_report(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    def offline(timeout_s: float):  # noqa: ANN202, ARG001
        def fetch(url: str) -> int:
            raise OSError("offline")
        return fetch

    monkeypatch.setattr(deps_check, "_default_fetch", offline)
    s, rid, _, tester, b = factory_run(settings)
    tester_role.record_task_prepare_failure(s, rid, "T1", "none")
    _done(s, rid, b, {"requirements.txt": "requests\n", "app.py": "x = 1\n"})
    tester_role.run_task_test(s, rid, "T1")
    [rep] = [e.payload for e in s.store.events.query(rid, types=[EventType.HANDOFF])
             if e.payload["schema"] == "TestReport"]
    assert rep["from_id"] == tester.id and rep["to_id"] == b.id
    data = rep["data"]
    assert data["task_id"] == "T1" and data["passed"] is False
    assert any(r.startswith("build:") for r in data["ran"])
    assert "package check: pypi:requests (registry not reachable)" in data["could_not_run"]


def test_deps_check_off_skips(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps_check, "_default_fetch",
                        lambda timeout_s: lambda url: 404)
    settings.deps_check = False
    s, rid, _, _, b = factory_run(settings)
    tester_role.record_task_prepare_failure(s, rid, "T1", "none")
    _done(s, rid, b, {"requirements.txt": "fastapi-magic\n"})
    v = tester_role.run_task_test(s, rid, "T1")
    assert not any("package does not exist" in f for f in v.failures)


@pytest.fixture(autouse=True)
def _no_registry_cache() -> None:
    deps_check._CACHE.clear()
