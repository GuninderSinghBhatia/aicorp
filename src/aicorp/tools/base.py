"""Tool layer contracts. FROZEN CONTRACT (Phase 0). Part C 2.6.

A tool = name + description + pydantic args model + handler(ctx, args) -> str.
Handlers raise aicorp.errors.ToolDenied for refusals (bad path, bad target); the registry
turns that into a tool.denied event and an error string the agent sees.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel

from aicorp.models.org import AgentSpec

if TYPE_CHECKING:
    from aicorp.services import Services

# Every tool name in V1. Role allowlists (AgentSpec.tools) must be subsets of this.
TOOL_NAMES: tuple[str, ...] = (
    "send_memo",  # all agents
    "read_file",
    "write_file",
    "list_files",
    "run_shell",
    "run_tests",
    "declare_done",  # CEO only: tells the runtime the deliverable is ready for the tester
    # V2
    "hire",  # agents with can_hire: create a sub-agent (Part C 2.7)
    "request_retire",  # managers: ask HR to retire one of their own reports
    # V7 sandbox (docs/sandbox-and-github.md); only offered when settings.sandbox_tools
    "sandbox_create",
    "sandbox_exec",
    "sandbox_read",
    "sandbox_write",
    "sandbox_destroy",
    # V7 repo; only offered when settings.repo_backend != "off"
    "repo_create",  # CEO only
    "repo_branch",
    "repo_commit_push",
    "repo_open_pr",
    "repo_merge",  # CEO only, and only after a passing tester verdict for the PR head
    # Shared task board (2026-12-03): every seat that can send memos can update its tasks
    "update_task",
)

# FROZEN tool argument names (args_model fields). Scripts for the fake LLM rely on these.
#   send_memo(to: str  [agent NAME], kind: MemoKind, subject: str, body: str,
#             artifact_refs: list[str] = [], requires_response: bool = False)
#   read_file(path: str)
#   write_file(path: str, content: str)          -> returns the artifact id
#   list_files()
#   run_shell(cmd: str, timeout: int = 60)
#   run_tests(target: str = "")                  -> runs the approved test_command (+ target)
#   declare_done(summary: str)
# V2 (FROZEN):
#   send_memo also accepts to="team:<team>" (fan-out to active, non-protected members except
#             the sender) and an optional thread_id: str = "" to reply inside a thread.
#   read_file(path) also accepts an artifact id (ULID) in place of a path.
#   hire(**HireRequest fields)                    -> returns the new agent's name
#   request_retire(agent: str [NAME], reason: str)
# Task board (2026-12-03):
#   update_task(task_id: str, status: todo|in_progress|blocked|done|None = None,
#               note: str = "", owner: str = "" [NAME])
# Planning / tester-private tools (not in the registry):
#   propose_org(**OrgProposal fields)           roles/ceo.py
#   submit_review(passed: bool, failures: list[str] = [])   roles/tester.py

# Default V1 allowlists per role. Tester tools are read-only; the tester never gets
# write_file or send_memo, and no role has a tool that touches events or verdicts.
ROLE_TOOLS: dict[str, list[str]] = {
    "ceo": ["send_memo", "read_file", "list_files", "declare_done", "hire", "request_retire"],
    "planner": ["send_memo", "read_file", "write_file", "list_files", "hire", "request_retire"],
    "builder": ["send_memo", "read_file", "write_file", "list_files", "run_shell", "run_tests",
                "hire", "request_retire"],
    "fixer": ["send_memo", "read_file", "write_file", "list_files", "run_shell", "run_tests",
              "hire", "request_retire"],
    "tester": ["read_file", "list_files", "run_tests"],
    "hr": [],  # HR acts through deterministic policy code; its LLM only writes reports
    # V3 content studio seats (roles/templates/content_studio.yaml): markdown deliverables,
    # no shell or tests. Only the script writer may hire (one helper, if useful).
    "script_writer": ["send_memo", "read_file", "write_file", "list_files", "hire",
                      "request_retire"],
    "video_editor": ["send_memo", "read_file", "write_file", "list_files"],
    "social_manager": ["send_memo", "read_file", "write_file", "list_files"],
}
# Task board (2026-12-03): every role that sends memos may update its tasks.
for _tools in ROLE_TOOLS.values():
    if "send_memo" in _tools and "update_task" not in _tools:
        _tools.append("update_task")
del _tools
# V7: tools a role gets IN ADDITION to ROLE_TOOLS when the module is switched on. They are
# kept out of ROLE_TOOLS so runs with the modules off (the default) see no new tools.
SANDBOX_TOOLS: tuple[str, ...] = ("sandbox_create", "sandbox_exec", "sandbox_read",
                                  "sandbox_write", "sandbox_destroy")
OPTIONAL_ROLE_TOOLS: dict[str, dict[str, list[str]]] = {
    "sandbox": {"builder": list(SANDBOX_TOOLS), "fixer": list(SANDBOX_TOOLS)},
    # Only builder and fixer write to the repo; the CEO creates it and merges.
    "repo": {
        "ceo": ["repo_create", "repo_merge"],
        "builder": ["repo_branch", "repo_commit_push", "repo_open_pr"],
        "fixer": ["repo_branch", "repo_commit_push", "repo_open_pr"],
    },
}


BOARD_TOOL = "update_task"


def with_board_tool(tools: list[str]) -> list[str]:
    """Task board (2026-12-03): update_task goes with send_memo, whatever list a seat came
    from (the CEO's proposal or a template, a hire request), so neither has to name it."""
    if "send_memo" in tools and BOARD_TOOL not in tools:
        return [*tools, BOARD_TOOL]
    return list(tools)


def extra_tools_for_role(role: str, settings: Any) -> list[str]:
    """V7 tools this role gets under `settings` (empty when the modules are off)."""
    out: list[str] = []
    if getattr(settings, "sandbox_tools", False):
        out += OPTIONAL_ROLE_TOOLS["sandbox"].get(role, [])
    if getattr(settings, "repo_backend", "off") not in ("off", "", None):
        out += OPTIONAL_ROLE_TOOLS["repo"].get(role, [])
    elif settings is not None:
        # GitHub connected in the UI: the project repo is created automatically (one per
        # project, named after it), so the CEO only merges; builders and fixers push.
        from aicorp.repos.manager import repos_enabled

        if repos_enabled(settings):
            out += [t for t in OPTIONAL_ROLE_TOOLS["repo"].get(role, []) if t != "repo_create"]
    return out


def allowed_tools(role: str, settings: Any = None) -> list[str]:
    """ROLE_TOOLS[role] plus the V7 extras that are switched on."""
    return [*ROLE_TOOLS.get(role, []), *extra_tools_for_role(role, settings)]


# Hired sub-agents (any role not listed above) may get any subset of their parent's tools
# except declare_done (CEO only). V2 builder's call.
CEO_ONLY_TOOLS: frozenset[str] = frozenset({"declare_done"})


@dataclass(frozen=True)
class ToolContext:
    services: "Services"
    run_id: str
    agent: AgentSpec


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Callable[[ToolContext, Any], str]  # receives a validated args_model instance

    def schema(self) -> dict[str, Any]:
        """OpenAI function-tool format, accepted by LangChain bind_tools."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.args_model.model_json_schema(),
            },
        }


class ToolResult(BaseModel):
    ok: bool
    output: str


class ToolRegistry(Protocol):
    def specs_for(self, agent: AgentSpec) -> list[ToolSpec]:
        """Tools in the agent's allowlist (unknown names ignored)."""
        ...

    def schemas_for(self, agent: AgentSpec) -> list[dict[str, Any]]: ...

    def execute(self, ctx: ToolContext, name: str, args: dict[str, Any]) -> ToolResult:
        """1. services.gate.check(ctx.agent) - Halted / TurnAborted propagate to the caller.
        2. name not in ctx.agent.tools (or unknown) -> emit tool.denied, return ok=False.
        3. validate args with args_model; invalid -> emit tool.denied, return ok=False.
        4. run handler. ToolDenied -> emit tool.denied, ok=False. Other exceptions ->
           emit tool.call with ok=False and the error text, return ok=False.
        5. success -> emit tool.call (payload: tool, args truncated to 500 chars, ok,
           output preview), return ok=True with the handler's output.
        """
        ...
