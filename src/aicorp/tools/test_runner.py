"""Test runner (run_tests tool, and the tester's deterministic check). Part C 2.6, 2.9.

Runs the approved proposal's test_command (plus an optional target) in the workspace and
returns the REAL exit code and the output tail. Uses tools/shell.run_command, so the same
caveat applies: not a security boundary in V1.
"""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import BaseModel, Field

from aicorp.errors import ToolDenied
from aicorp.tools.base import ToolContext, ToolSpec
from aicorp.tools.shell import ShellResult, format_result, run_command
from aicorp.workspace.manager import Workspace

# A target is a workspace path or pytest node id: no spaces or shell metacharacters, so
# callers without run_shell (the tester) cannot smuggle extra commands into the shell.
_TARGET_RE = re.compile(r"^(?!-)[A-Za-z0-9_./\\\-]+(::[A-Za-z0-9_.\-\[\]]+)*$")


def validate_target(ws: Workspace, target: str) -> str:
    """Return the target normalised to a workspace-relative POSIX path (+ node id)."""
    target = target.strip()
    if not target:
        return ""
    if not _TARGET_RE.match(target):
        raise ToolDenied(
            f"invalid test target {target!r}: use a workspace path or pytest node id "
            "like tests/test_app.py::test_add"
        )
    path, sep, node = target.partition("::")
    rel = ws.relpath(path)
    if rel.startswith("-") or rel == ".":
        raise ToolDenied(f"invalid test target {target!r}")
    return rel + (sep + node if sep else "")


def run_tests(
    ws: Workspace, test_command: str, target: str, *, timeout_s: float, output_cap: int
) -> ShellResult:
    cmd = test_command.strip()
    tgt = validate_target(ws, target)
    if tgt:
        cmd = f"{cmd} {tgt}"
    return run_command(cmd, Path(ws.root), timeout_s, output_cap)


# ---- run_tests tool -----------------------------------------------------------------


class RunTestsArgs(BaseModel):
    target: str = Field(
        default="",
        description="Optional test file or pytest node id; empty runs the whole suite.",
    )


def _run_tests(ctx: ToolContext, args: RunTestsArgs) -> str:
    services = ctx.services
    run = services.store.get_run(ctx.run_id)
    if run.approved_proposal is None:
        raise ToolDenied("no approved test command yet (the org is not approved)")
    ws = services.workspaces.get(ctx.run_id)
    result = run_tests(
        ws,
        run.approved_proposal.test_command,
        args.target,
        timeout_s=services.settings.shell_timeout_s,
        output_cap=services.settings.shell_output_cap_chars,
    )
    return format_result(result)


RUN_TESTS = ToolSpec(
    name="run_tests",
    description=(
        "Run the approved test command in the workspace (optionally on one target). "
        "Returns exit_code=N and the output tail; exit_code=0 means all tests passed."
    ),
    args_model=RunTestsArgs,
    handler=_run_tests,
)
