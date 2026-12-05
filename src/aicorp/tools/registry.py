"""Tool registry. S4 implements tools.base.ToolRegistry with every tool in TOOL_NAMES.

Tool modules: tools/workspace.py (read_file, write_file, list_files),
tools/shell.py (run_shell), tools/test_runner.py (run_tests),
tools/memo_tools.py (send_memo), tools/org_tools.py (declare_done, hire,
request_retire).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any

from pydantic import ValidationError

from aicorp.errors import ToolDenied
from aicorp.models.events import EventType
from aicorp.models.org import AgentSpec
from aicorp.redact import redact
from aicorp.tools.base import TOOL_NAMES, ToolContext, ToolRegistry, ToolResult, ToolSpec
from aicorp.tools.memo_tools import SEND_MEMO
from aicorp.tools.org_tools import DECLARE_DONE, HIRE, REQUEST_RETIRE
from aicorp.tools.repo_tools import (
    REPO_BRANCH,
    REPO_COMMIT_PUSH,
    REPO_CREATE,
    REPO_MERGE,
    REPO_OPEN_PR,
)
from aicorp.tools.sandbox_tools import (
    SANDBOX_CREATE,
    SANDBOX_DESTROY,
    SANDBOX_EXEC,
    SANDBOX_READ,
    SANDBOX_WRITE,
)
from aicorp.tools.shell import RUN_SHELL
from aicorp.tools.task_tools import (
    ADD_TASKS,
    ANSWER_QUESTION,
    ASK_QUESTION,
    ASSIGN_TASK,
    TASK_DONE,
)
from aicorp.tools.test_runner import RUN_TESTS
from aicorp.tools.workspace import LIST_FILES, READ_FILE, WRITE_FILE

_ARGS_PREVIEW = 500
_OUTPUT_PREVIEW = 500
# run_tests output (tools.test_runner.format_test_result): first line "exit_code=N...",
# then the pytest output, then a "tests_ok=yes|no" line (a changed-files note may follow).
_EXIT_CODE_RE = re.compile(r"\Aexit_code=(-?\d+)")
_TESTS_OK_RE = re.compile(r"^tests_ok=(yes|no)\s*$", re.M)


def test_result_fields(output: Any) -> dict[str, Any]:
    """{"tests_ok": bool, "exit_code": int} parsed from the FULL run_tests output (V3: the
    first_build meeting trigger reads these instead of the 500-char preview). Keys that
    cannot be parsed are left out. The last tests_ok line wins (it is the runner's own)."""
    if not isinstance(output, str):
        return {}
    fields: dict[str, Any] = {}
    ok = _TESTS_OK_RE.findall(output)
    if ok:
        fields["tests_ok"] = ok[-1] == "yes"
    code = _EXIT_CODE_RE.match(output)
    if code:
        fields["exit_code"] = int(code.group(1))
    return fields


def _preview(value: Any, limit: int) -> str:
    """Truncated, redacted text for event payloads (secrets never reach the event log)."""
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    text = redact(text)
    return text if len(text) <= limit else text[:limit] + "..."


class DefaultToolRegistry:
    """Implements ToolRegistry.execute exactly as documented in tools/base.py."""

    def __init__(self, specs: Iterable[ToolSpec]) -> None:
        self._specs: dict[str, ToolSpec] = {s.name: s for s in specs}

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def specs_for(self, agent: AgentSpec) -> list[ToolSpec]:
        return [self._specs[n] for n in agent.tools if n in self._specs]

    def schemas_for(self, agent: AgentSpec) -> list[dict[str, Any]]:
        return [s.schema() for s in self.specs_for(agent)]

    def _deny(self, ctx: ToolContext, name: str, args: Any, reason: str) -> ToolResult:
        ctx.services.store.events.emit(
            ctx.run_id, EventType.TOOL_DENIED, ctx.agent.id,
            payload={"tool": name, "args": _preview(args, _ARGS_PREVIEW), "reason": redact(reason),
                     "agent_name": ctx.agent.name},
        )
        return ToolResult(ok=False, output=f"denied: {redact(reason)}")

    def execute(self, ctx: ToolContext, name: str, args: dict[str, Any]) -> ToolResult:
        # 1. Gate first: Halted / TurnAborted propagate to the caller.
        ctx.services.gate.check(ctx.agent)
        # 2. Allowlist.
        spec = self._specs.get(name)
        if spec is None or name not in ctx.agent.tools:
            return self._deny(ctx, name, args, f"tool {name!r} is not in your allowlist")
        # 3. Argument validation.
        try:
            parsed = spec.args_model.model_validate(args if args is not None else {})
        except ValidationError as e:
            msg = "; ".join(f"{'.'.join(map(str, err['loc'])) or 'args'}: {err['msg']}"
                            for err in e.errors())
            return self._deny(ctx, name, args, f"invalid arguments: {msg}")
        # 3b. V5 least-privilege / high-risk policy (security/policy.py).
        from aicorp.security.policy import check_tool_use

        if (reason := check_tool_use(ctx, name, parsed)) is not None:
            return self._deny(ctx, name, args, reason)
        # 4. Run.
        try:
            output = spec.handler(ctx, parsed)
        except ToolDenied as e:
            return self._deny(ctx, name, args, str(e))
        except Exception as e:  # noqa: BLE001 - surfaced to the agent and the event log
            err = redact(f"{type(e).__name__}: {e}")
            ctx.services.store.events.emit(
                ctx.run_id, EventType.TOOL_CALL, ctx.agent.id,
                payload={"tool": name, "args": _preview(args, _ARGS_PREVIEW), "ok": False,
                         "error": _preview(err, _OUTPUT_PREVIEW), "agent_name": ctx.agent.name},
            )
            return ToolResult(ok=False, output=f"error: {err}")
        # 5. Success.
        payload: dict[str, Any] = {
            "tool": name, "args": _preview(args, _ARGS_PREVIEW), "ok": True,
            "output": _preview(output, _OUTPUT_PREVIEW), "agent_name": ctx.agent.name,
        }
        if name == RUN_TESTS.name:  # V3: first_build reads these, not the preview
            payload.update(test_result_fields(output))
        ctx.services.store.events.emit(ctx.run_id, EventType.TOOL_CALL, ctx.agent.id,
                                       payload=payload)
        return ToolResult(ok=True, output=output)


ALL_TOOLS: tuple[ToolSpec, ...] = (
    SEND_MEMO, READ_FILE, WRITE_FILE, LIST_FILES, RUN_SHELL, RUN_TESTS, DECLARE_DONE,
    HIRE, REQUEST_RETIRE,
    SANDBOX_CREATE, SANDBOX_EXEC, SANDBOX_READ, SANDBOX_WRITE, SANDBOX_DESTROY,
    REPO_CREATE, REPO_BRANCH, REPO_COMMIT_PUSH, REPO_OPEN_PR, REPO_MERGE,
    ASSIGN_TASK, ADD_TASKS, TASK_DONE, ASK_QUESTION, ANSWER_QUESTION,
)
if {t.name for t in ALL_TOOLS} != set(TOOL_NAMES):  # pragma: no cover - import-time guard
    raise RuntimeError("tool registry is out of sync with TOOL_NAMES")


def build_registry() -> ToolRegistry:
    return DefaultToolRegistry(ALL_TOOLS)
