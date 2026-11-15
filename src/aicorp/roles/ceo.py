"""CEO role and org construction. S4 Roles implements. Part C 2.13, Part D V1 item 6.

Signatures are FROZEN (runtime calls them); bodies are S4's.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from pydantic import ValidationError

from aicorp.config import Settings
from aicorp.models.org import AgentSpec, OrgProposal
from aicorp.tools.base import ROLE_TOOLS

# OpenAI-format schema of the planning-only tool the CEO calls in ceo_plan to return its
# proposal. Parameters = OrgProposal.model_json_schema(). Not part of the tool registry.
PROPOSE_ORG_TOOL_NAME = "propose_org"

TEMPLATES_DIR = Path(__file__).parent / "templates"
DEFAULT_TEMPLATE = "code_company"
# Roles the CEO may staff in V1 (fixed shape). CEO and tester are created by the runtime.
TEAM_ROLES: tuple[str, ...] = ("planner", "builder", "fixer")
_RESERVED_NAMES = frozenset({"ceo", "tester", "owner", "system"})
_TEMPLATE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def propose_org_tool_schema() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": PROPOSE_ORG_TOOL_NAME,
            "description": (
                "Submit the org chart (planner, builder, fixer), a testable spec, acceptance "
                "criteria and the test command. Call exactly once."
            ),
            "parameters": OrgProposal.model_json_schema(),
        },
    }


def load_template(name: str) -> dict[str, Any]:
    """Parse roles/templates/<name>.yaml. Raises FileNotFoundError for unknown names."""
    if not _TEMPLATE_NAME_RE.match(name or ""):
        raise FileNotFoundError(f"unknown template: {name!r}")
    return dict(_load_template_cached(name))


@lru_cache(maxsize=8)
def _load_template_cached(name: str) -> dict[str, Any]:
    path = TEMPLATES_DIR / f"{name}.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"unknown template: {name!r}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"template {name!r} is not a mapping")
    return data


def _cap(settings: Settings) -> float:
    return settings.limits.company_budget_usd


def ceo_agent_spec(run_id: str, settings: Settings) -> AgentSpec:
    """CEO: depth 0, parent None, reports_to "owner", role "ceo", ROLE_TOOLS["ceo"],
    model settings.model_for_role("ceo"), budget = a template-defined share of the cap."""
    t = load_template(DEFAULT_TEMPLATE)["ceo"]
    return AgentSpec(
        run_id=run_id,
        name=t.get("name", "ceo"),
        role="ceo",
        team=t.get("team", "leadership"),
        parent_id=None,
        reports_to="owner",
        system_prompt=t["system_prompt"].strip(),
        tools=list(ROLE_TOOLS["ceo"]),
        model=settings.model_for_role("ceo"),
        budget_usd=_round_usd(float(t["budget_share"]) * _cap(settings)),
        depth=0,
    )


def tester_agent_spec(run_id: str, settings: Settings) -> AgentSpec:
    """Tester: protected=True, parent None, reports_to "owner", depth 0 (outside the CEO
    subtree), ROLE_TOOLS["tester"] (read-only + run_tests), strong model."""
    t = load_template(DEFAULT_TEMPLATE)["tester"]
    return AgentSpec(
        run_id=run_id,
        name=t.get("name", "tester"),
        role="tester",
        team=t.get("team", "independent"),
        parent_id=None,
        reports_to="owner",
        system_prompt=t["system_prompt"].strip(),
        tools=list(ROLE_TOOLS["tester"]),
        model=settings.model_for_role("tester"),
        budget_usd=_round_usd(float(t["budget_share"]) * _cap(settings)),
        depth=0,
        protected=True,
    )


def build_plan_messages(goal: str, template: dict[str, Any]) -> list[BaseMessage]:
    """System + human messages asking the CEO to call propose_org exactly once with an
    org chart (planner, builder, fixer in V1), a testable spec, acceptance criteria and
    the test command."""
    ceo_prompt = (template.get("ceo") or {}).get("system_prompt", "You are the CEO.").strip()
    cap = template.get("company_budget_usd")
    seats = []
    for r in template.get("roles", []):
        share = float(r.get("budget_share", 0))
        budget = f"${share * float(cap):.2f}" if cap else f"{share:.0%} of the company budget"
        seats.append({
            "name": r["name"], "role": r["role"], "team": r.get("team", "engineering"),
            "tools": r.get("tools", ROLE_TOOLS.get(r["role"], [])),
            "suggested_budget": budget, "system_prompt": r.get("system_prompt", "").strip(),
        })
    test_cmd = template.get("default_test_command", OrgProposal.model_fields["test_command"].default)
    system = (
        f"{ceo_prompt}\n\n"
        "Planning step: call the propose_org tool exactly once. Include one seat each for "
        "planner, builder and fixer (adapt the template prompts to the goal; tools must "
        "come from the template's list for that role). Write a spec precise enough to test, "
        "3-8 concrete acceptance criteria, and a test command that exits 0 only when all "
        "tests pass. budget_usd is in US dollars; totals above the company cap are scaled "
        "down. The independent tester is added by the system, do not propose it."
    )
    human = (
        f"Owner's goal:\n{goal}\n\n"
        f"Template '{template.get('name', DEFAULT_TEMPLATE)}' seats:\n"
        f"{json.dumps(seats, indent=1)}\n\n"
        f"Default test command: {test_cmd}"
    )
    return [SystemMessage(content=system), HumanMessage(content=human)]


_SHELL_META = frozenset(";&|><`$()\n\r")
_TEST_FLAGS = frozenset({"-q", "-x", "-qx", "-xq"})
_TEST_ARG_RE = re.compile(r"^(?!-)[A-Za-z0-9_./\\\-]+(::[A-Za-z0-9_.\-\[\]]+)*$")


def validate_test_command(cmd: str) -> str:
    """The CEO picks the command the tester runs, so it is held to a narrow shape:
    `python -m pytest`, then only -q / -x flags, `-p no:cacheprovider`, and plain
    workspace paths or pytest node ids; no shell metacharacters. Returns the command
    with single spaces; raises ValueError otherwise."""
    bad = sorted({c for c in cmd if c in _SHELL_META})
    if bad:
        raise ValueError(f"test command contains shell metacharacters {bad!r}: {cmd!r}")
    tokens = cmd.split()
    if tokens[:3] != ["python", "-m", "pytest"]:
        raise ValueError(f"test command must start with 'python -m pytest': {cmd!r}")
    rest = tokens[3:]
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in _TEST_FLAGS:
            i += 1
        elif tok == "-p" and i + 1 < len(rest) and rest[i + 1] == "no:cacheprovider":
            i += 2
        elif _TEST_ARG_RE.match(tok) and ".." not in tok.replace("\\", "/").split("/"):
            i += 1
        else:
            raise ValueError(
                f"test command argument {tok!r} not allowed (only -q, -x, "
                "-p no:cacheprovider and workspace paths or node ids)"
            )
    return " ".join(tokens)


def parse_proposal(message: AIMessage) -> OrgProposal:
    """Extract and validate the propose_org tool call. Raises ValueError if missing or
    invalid. Drops tools not in ROLE_TOOLS for that role (V1 is a fixed shape)."""
    calls = [tc for tc in (message.tool_calls or []) if tc.get("name") == PROPOSE_ORG_TOOL_NAME]
    if not calls:
        raise ValueError("the CEO did not call propose_org")
    args = calls[0].get("args")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError as e:
            raise ValueError(f"propose_org arguments are not JSON: {e}") from e
    try:
        proposal = OrgProposal.model_validate(args or {})
    except ValidationError as e:
        raise ValueError(f"invalid propose_org arguments: {e}") from e
    if not proposal.roles:
        raise ValueError("proposal has no roles")
    if not proposal.spec.strip():
        raise ValueError("proposal has an empty spec")
    if not proposal.acceptance_criteria:
        raise ValueError("proposal has no acceptance criteria")
    if not proposal.test_command.strip():
        raise ValueError("proposal has an empty test command")
    proposal.test_command = validate_test_command(proposal.test_command)
    names: set[str] = set()
    for r in proposal.roles:
        if r.role not in TEAM_ROLES:
            raise ValueError(f"role {r.role!r} is not allowed in V1 (allowed: {TEAM_ROLES})")
        if r.name in names or r.name.lower() in _RESERVED_NAMES or not r.name.strip():
            raise ValueError(f"invalid or duplicate seat name {r.name!r}")
        names.add(r.name)
        allowed = ROLE_TOOLS[r.role]
        r.tools = [t for t in dict.fromkeys(r.tools) if t in allowed]
    return proposal


def _round_usd(x: float) -> float:
    return round(max(x, 0.0), 6)


def _floor_usd(x: float) -> float:
    """Round to a millionth of a dollar, never above x (scaled sums stay within limit)."""
    b = round(max(x, 0.0), 6)
    if b > x:
        b = max(round(b - 1e-6, 6), 0.0)
    return b


def team_agent_specs(
    run_id: str, proposal: OrgProposal, ceo: AgentSpec, settings: Settings
) -> list[AgentSpec]:
    """One AgentSpec per RoleProposal: parent_id = reports_to = ceo.id, depth 1.
    Budgets are scaled down proportionally if CEO + tester + team would exceed
    cap * (1 - settings.budget_reserve_fraction)."""
    tester_budget = tester_agent_spec(run_id, settings).budget_usd
    usable = _cap(settings) * (1 - settings.budget_reserve_fraction)
    available = max(usable - ceo.budget_usd - tester_budget, 0.0)
    total = sum(r.budget_usd for r in proposal.roles)
    factor = 1.0 if total <= available else (available / total if total > 0 else 0.0)
    return [
        AgentSpec(
            run_id=run_id,
            name=r.name,
            role=r.role,
            team=r.team,
            parent_id=ceo.id,
            reports_to=ceo.id,
            system_prompt=r.system_prompt.strip(),
            tools=[t for t in r.tools if t in ROLE_TOOLS.get(r.role, [])],
            model=settings.model_for_role(r.role),
            budget_usd=r.budget_usd if factor == 1.0 else _floor_usd(r.budget_usd * factor),
            depth=1,
        )
        for r in proposal.roles
    ]
