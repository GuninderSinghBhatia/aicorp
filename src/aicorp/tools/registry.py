"""Tool registry. S4 implements tools.base.ToolRegistry with every tool in TOOL_NAMES.

Tool modules: tools/workspace.py (read_file, write_file, list_files),
tools/shell.py (run_shell), tools/test_runner.py (run_tests),
tools/org_tools.py (send_memo, declare_done).
"""

from __future__ import annotations

from aicorp.tools.base import ToolRegistry


def build_registry() -> ToolRegistry:
    raise NotImplementedError("S4")
