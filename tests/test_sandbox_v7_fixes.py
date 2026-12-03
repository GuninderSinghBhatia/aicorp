"""Workspace disk limit for agent sandboxes (V7 S1 review fix). The Docker-only fixes
(container separation, egress proxy, lifetime billing, labels, orphan gc) were removed with
Docker on 2026-12-03."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aicorp.config import Settings
from aicorp.tools.shell import ShellResult
from aicorp.workspace.sandbox import SubprocessSandbox, WorkspaceGuard


def test_workspace_guard_refuses_until_under_limit(tmp_path: Path) -> None:
    size = [1.0]
    events: list[tuple[str, dict[str, Any]]] = []
    sb = SubprocessSandbox(tmp_path, owner="a1", workspace_mb=10, size_fn=lambda _r: size[0],
                           on_event=lambda t, p: events.append((t, p)))
    ok = sb.run("echo one", timeout_s=20, output_cap=1000)
    assert ok.exit_code == 0 and not events
    size[0] = 50.0  # the command grew the workspace past the limit
    hit = sb.run("echo two", timeout_s=20, output_cap=1000)
    assert "disk limit" in hit.output
    assert events[-1][0] == "sandbox.limit_hit" and events[-1][1]["limit"] == "disk"
    assert events[-1][1]["agent"] == "a1" and events[-1][1]["scope"] == "workspace"
    refused = sb.run("echo three", timeout_s=20, output_cap=1000)
    assert refused.exit_code == 125 and "over the 10 MB limit" in refused.output
    assert sb.run("rm -rf big", timeout_s=20, output_cap=1000).exit_code != 125  # may free
    size[0] = 2.0
    assert sb.run("echo four", timeout_s=20, output_cap=1000).exit_code == 0


def test_guard_unit() -> None:
    g = WorkspaceGuard(Path("."), 5, lambda _r: 9.0, "o", lambda t, p: None)
    assert g.before("echo") is None
    g.after(ShellResult(0, "", False))
    assert g.before("echo") is not None and g.before("git clean -fdx") is None


def test_setting_default(settings: Settings) -> None:
    assert settings.sandbox_workspace_mb == 2048

