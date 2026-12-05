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


def factory_run(settings: Settings, llm=None, *, assign: bool = True):  # noqa: ANN001, ANN201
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
    if assign:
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


# ---- Task 7: specialist reviewers --------------------------------------------------------

from typing import Any  # noqa: E402

from langchain_core.messages import AIMessage  # noqa: E402

from aicorp.models.budget import Usage  # noqa: E402
from aicorp.roles import reviewers  # noqa: E402
from aicorp.runtime.llm import LLMResponse  # noqa: E402


class _Reviews:
    """Answers submit_review calls from a queue; records each prompt."""

    def __init__(self, *replies: dict[str, Any] | None) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    def call(self, agent, messages, tools):  # noqa: ANN001, ANN201
        names = [t.get("function", t)["name"] for t in tools]
        if reviewers.SUBMIT_REVIEW in names:
            self.prompts.append("\n".join(str(m.content) for m in messages))
            reply = self.replies.pop(0) if self.replies else {"approved": True, "comments": []}
            if reply is None:
                return LLMResponse(message=AIMessage(content="looks fine"),
                                   usage=Usage(tokens_in=1, tokens_out=1), model=agent.model)
            return LLMResponse(message=AIMessage(content="", tool_calls=[{
                "name": reviewers.SUBMIT_REVIEW, "args": reply, "id": "r", "type": "tool_call"}]),
                usage=Usage(tokens_in=10, tokens_out=10), model=agent.model)
        return LLMResponse(message=AIMessage(content="ok"), usage=Usage(tokens_in=1, tokens_out=1),
                           model=agent.model)


def _reviewing(settings: Settings, llm: _Reviews, size: str | None = None):  # noqa: ANN202
    s, rid, ceo, tester, b = factory_run(settings, llm=llm)
    if size:
        s.store.events.emit(rid, EventType.RUN_TRIAGED, SYSTEM, payload={
            "size": size, "reason": "r", "brief": {}})
    _done(s, rid, b, {"app.py": "def add(a, b):\n    return a + b\n"})
    s.store.events.emit(rid, EventType.TASK_VERDICT, tester.id, payload={
        "task_id": "T1", "passed": True, "failures": [], "attempt": 1, "commit": "x"})
    assert tasks_mod.get_task(s, rid, "T1").status == "reviewing"
    return s, rid, ceo, b


BLOCKER = {"approved": False, "comments": [
    {"file": "app.py", "line": 2, "severity": "blocker", "text": "no input validation"}]}


def test_specialties_by_size() -> None:
    assert reviewers.specialties("medium") == ["all"]
    assert reviewers.specialties("small") == ["all"]
    assert reviewers.specialties("large") == ["security", "tests", "style", "performance"]


def test_medium_has_one_combined_review(settings: Settings) -> None:
    llm = _Reviews()
    s, rid, _, _ = _reviewing(settings, llm, size="medium")
    out = reviewers.review_task(s, rid, "T1")
    assert [r.specialty for r in out] == ["all"] and out[0].approved
    assert tasks_mod.get_task(s, rid, "T1").status == "merging"
    assert "Find security problems" in llm.prompts[0] and "avoidable slowness" in llm.prompts[0]


def test_large_has_four_specialist_reviews(settings: Settings) -> None:
    llm = _Reviews()
    s, rid, _, _ = _reviewing(settings, llm, size="large")
    out = reviewers.review_task(s, rid, "T1")
    assert [r.specialty for r in out] == ["security", "tests", "style", "performance"]
    hand = [e.payload for e in s.store.events.query(rid, types=[EventType.HANDOFF])
            if e.payload["schema"] == "Review"]
    assert len(hand) == 4


def test_blocker_rejects_and_memos_builder(settings: Settings) -> None:
    llm = _Reviews(BLOCKER)
    s, rid, _, b = _reviewing(settings, llm, size="medium")
    out = reviewers.review_task(s, rid, "T1")
    assert not out[0].approved
    t = tasks_mod.get_task(s, rid, "T1")
    assert (t.status, t.attempts) == ("assigned", 1)
    assert any("app.py:2: no input validation" in f for f in t.failures)
    memo = [m for m in s.store.unread_memos(b.id) if m.kind == "review"][-1]
    assert "app.py:2" in memo.body and "task_done" in memo.body


def test_minor_only_approves(settings: Settings) -> None:
    llm = _Reviews({"approved": False, "comments": [
        {"file": "app.py", "severity": "minor", "text": "name could be clearer"}]})
    s, rid, _, _ = _reviewing(settings, llm, size="medium")
    assert reviewers.review_task(s, rid, "T1")[0].approved
    assert tasks_mod.get_task(s, rid, "T1").status == "merging"


def test_no_tool_call_counts_as_approved(settings: Settings) -> None:
    s, rid, _, _ = _reviewing(settings, _Reviews(None), size="medium")
    [r] = reviewers.review_task(s, rid, "T1")
    assert r.approved
    [ev] = s.store.events.query(rid, types=[EventType.TASK_REVIEWED])
    assert ev.payload["reviews"][0]["skipped"] is True


def test_reviewer_sees_diff_as_untrusted(settings: Settings) -> None:
    llm = _Reviews()
    s, rid, _, _ = _reviewing(settings, llm, size="medium")
    reviewers.review_task(s, rid, "T1")
    p = llm.prompts[0]
    assert "+def add(a, b):" in p and "untrusted" in p.lower()
    assert "do one" in p  # the task spec


def test_reviewer_seat_is_independent(settings: Settings) -> None:
    s, rid, ceo, _ = _reviewing(settings, _Reviews(), size="medium")
    rev = reviewers.ensure_reviewer(s, rid)
    assert rev.role == "reviewer" and rev.protected and rev.parent_id is None
    assert reviewers.ensure_reviewer(s, rid).id == rev.id  # one seat


def test_prepared_visible_tests_reach_the_task_branch(settings: Settings) -> None:
    from aicorp.runtime.fake_llm import tool_call

    test_src = "from app import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
    llm = FakeLLM({"tester@prepare": [tool_call("write_acceptance_tests", {"files": {
        "test_add_a.py": test_src, "test_add_b.py": test_src.replace("test_add", "test_b")}})],
        "tester": [tool_call("submit_review", {"passed": True, "failures": []})]})
    s, rid, _, _, b = factory_run(settings, llm, assign=False)
    tester_role.prepare_task_tests(s, rid, "T1")
    assert factory.auto_assign(s, rid) == ["T1"]
    wt = factory.task_workspace(s, rid, "T1")
    assert list((wt.root / "acceptance_tests" / "tasks" / "T1").glob("test_*.py"))
    _done(s, rid, b, {"app.py": "def add(a, b):\n    return a + b\n"})
    v = tester_role.run_task_test(s, rid, "T1")
    assert v.passed, v.failures


def test_dispatch_starts_only_prepared_tasks(settings: Settings) -> None:
    from aicorp.runtime.dispatcher import dispatch

    s, rid, _, _, _ = factory_run(settings, assign=False)
    dispatch(s, {"run_id": rid, "superstep": 0})
    assert tasks_mod.get_task(s, rid, "T1").status == "todo"
    tester_role.record_task_prepare_failure(s, rid, "T1", "none")
    dispatch(s, {"run_id": rid, "superstep": 1})
    assert tasks_mod.get_task(s, rid, "T1").status == "assigned"


def test_task_suite_file_names_carry_the_task_id(settings: Settings) -> None:
    from aicorp.runtime.fake_llm import tool_call

    llm = FakeLLM({"tester@prepare": [tool_call("write_acceptance_tests", {"files": {
        "test_a.py": "def test_a():\n    pass\n", "test_b.py": "def test_b():\n    pass\n"}})]})
    s, rid, _, _, _ = factory_run(settings, llm, assign=False)
    tester_role.prepare_task_tests(s, rid, "T1")
    [prep] = [e.payload for e in s.store.events.query(rid, types=[EventType.TEST_PREPARED])
              if e.payload.get("task_id") == "T1"]
    assert prep["visible"] and all("/test_acceptance_t1_" in p for p in prep["visible"])
