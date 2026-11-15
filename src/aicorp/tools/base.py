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
