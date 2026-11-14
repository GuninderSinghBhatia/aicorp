"""CEO role and org construction. S4 Roles implements. Part C 2.13, Part D V1 item 6.

Signatures are FROZEN (runtime calls them); bodies are S4's.
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, BaseMessage

from aicorp.config import Settings
from aicorp.models.org import AgentSpec, OrgProposal

# OpenAI-format schema of the planning-only tool the CEO calls in ceo_plan to return its
# proposal. Parameters = OrgProposal.model_json_schema(). Not part of the tool registry.
PROPOSE_ORG_TOOL_NAME = "propose_org"


def propose_org_tool_schema() -> dict[str, Any]:
    raise NotImplementedError("S4")


def load_template(name: str) -> dict[str, Any]:
    """Parse roles/templates/<name>.yaml. Raises FileNotFoundError for unknown names."""
    raise NotImplementedError("S4")


def ceo_agent_spec(run_id: str, settings: Settings) -> AgentSpec:
    """CEO: depth 0, parent None, reports_to "owner", role "ceo", ROLE_TOOLS["ceo"],
    model settings.model_for_role("ceo"), budget = a template-defined share of the cap."""
    raise NotImplementedError("S4")


def tester_agent_spec(run_id: str, settings: Settings) -> AgentSpec:
    """Tester: protected=True, parent None, reports_to "owner", depth 0 (outside the CEO
    subtree), ROLE_TOOLS["tester"] (read-only + run_tests), strong model."""
    raise NotImplementedError("S4")


def build_plan_messages(goal: str, template: dict[str, Any]) -> list[BaseMessage]:
    """System + human messages asking the CEO to call propose_org exactly once with an
    org chart (planner, builder, fixer in V1), a testable spec, acceptance criteria and
    the test command."""
    raise NotImplementedError("S4")


def parse_proposal(message: AIMessage) -> OrgProposal:
    """Extract and validate the propose_org tool call. Raises ValueError if missing or
    invalid. Drops tools not in ROLE_TOOLS for that role (V1 is a fixed shape)."""
    raise NotImplementedError("S4")


def team_agent_specs(
    run_id: str, proposal: OrgProposal, ceo: AgentSpec, settings: Settings
) -> list[AgentSpec]:
    """One AgentSpec per RoleProposal: parent_id = reports_to = ceo.id, depth 1.
    Budgets are scaled down proportionally if CEO + tester + team would exceed
    cap * (1 - settings.budget_reserve_fraction)."""
    raise NotImplementedError("S4")
