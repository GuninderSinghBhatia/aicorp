"""Least-privilege and high-risk tool policy (V5). FROZEN signature (Phase 0); S2 implements.

DefaultToolRegistry.execute calls check_tool_use AFTER the allowlist and argument
validation and BEFORE the handler. Return None to allow, or a denial reason string: the
registry then emits tool.denied with that reason (and S2 may additionally emit
tool.approval_requested when the use needs the owner's approval; approvals come from
settings.approved_risks, e.g. "run_shell:network"). Must not raise.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aicorp.tools.base import ToolContext


def check_tool_use(ctx: "ToolContext", tool: str, args: Any) -> str | None:
    return None
