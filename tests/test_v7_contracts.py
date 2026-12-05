"""V7 Phase 0: the frozen sandbox/repo surface exists, switched off by default, and the
hooks are pass-through."""

from __future__ import annotations

from pathlib import Path

from aicorp.config import Settings
from aicorp.models.events import EventType
from aicorp.tools.base import (
    ROLE_TOOLS, TASK_ROLE_TOOLS, TOOL_NAMES, allowed_tools, extra_tools_for_role,
)


def test_v7_event_types_exist() -> None:
    for name in ("sandbox.limit_hit", "sandbox.destroyed", "sandbox.charged", "repo.created",
                 "repo.branch_created", "repo.pushed", "repo.pr_opened", "repo.merged",
                 "repo.denied", "repo.token_revoked"):
        assert EventType(name)


def test_modules_are_off_by_default(tmp_path: Path) -> None:
    s = Settings(home=tmp_path)
    assert s.repo_backend == "off" and not s.sandbox_tools and not s.sandbox_per_agent
    assert s.github_token is None
    for role in ROLE_TOOLS:
        assert extra_tools_for_role(role, s) == []
        # work-mode task tools are a ceiling here; only a tasks run grants them
        assert allowed_tools(role, s) == [*ROLE_TOOLS[role], *TASK_ROLE_TOOLS.get(role, [])]


def test_switching_a_module_on_adds_the_right_tools(tmp_path: Path) -> None:
    s = Settings(home=tmp_path, sandbox_tools=True, repo_backend="local")
    assert "sandbox_exec" in allowed_tools("builder", s) and "sandbox_exec" in allowed_tools("fixer", s)
    assert not any(t.startswith("sandbox_") for t in allowed_tools("ceo", s))
    # only builder and fixer write; the CEO creates the repo and merges
    assert {"repo_branch", "repo_commit_push", "repo_open_pr"} <= set(allowed_tools("builder", s))
    assert {"repo_create", "repo_merge"} <= set(allowed_tools("ceo", s))
    assert not any(t.startswith("repo_") for t in allowed_tools("tester", s))
    assert not any(t.startswith("repo_") for t in allowed_tools("planner", s))
    assert "repo_merge" not in allowed_tools("builder", s)


def test_token_is_not_in_the_settings_repr(tmp_path: Path) -> None:
    s = Settings(home=tmp_path, github_token="ghp_" + "a" * 36)
    assert "ghp_" not in repr(s) and "ghp_" not in str(s)


def test_every_new_tool_is_registered() -> None:
    from aicorp.tools.registry import build_registry

    reg = build_registry()
    for name in TOOL_NAMES:
        assert reg.get(name) is not None, name  # type: ignore[attr-defined]


def test_services_carry_the_v7_managers(tmp_path: Path) -> None:
    from aicorp.runtime.fake_llm import FakeLLM
    from aicorp.services import build_services

    svc = build_services(Settings(home=tmp_path), llm=FakeLLM())
    assert svc.repos is not None and not svc.repos.enabled
    assert svc.sandboxes is not None and svc.hiring.on_retire is not None
