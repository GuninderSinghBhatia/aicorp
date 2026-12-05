"""HR agent (protected, outside the CEO subtree). V2 stream S2 HR implements.
Signatures FROZEN (runtime calls them)."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from aicorp.config import Settings
from aicorp.errors import Halted, TurnAborted
from aicorp.models.events import EventType
from aicorp.models.org import OWNER, AgentSpec
from aicorp.observability import spans
from aicorp.runtime.llm import content_text, governed_call

if TYPE_CHECKING:
    from aicorp.services import Services

_log = logging.getLogger(__name__)

HR_ROLE = "hr"
TOP_SPENDERS = 3
_DEFAULT_PROMPT = (
    "You are HR. You write short, factual payroll reports for the owner. You do not make "
    "decisions."
)


def _usd(x: float) -> float:
    return round(max(float(x), 0.0), 6)


def hr_agent_spec(run_id: str, settings: Settings) -> AgentSpec:
    """HR: role "hr", name "hr", team "hr", protected=True, parent None, reports_to
    "owner", depth 0, tools ROLE_TOOLS["hr"] (none), cheap model, small budget share
    from the template (key `hr`)."""
    from aicorp.roles.ceo import DEFAULT_TEMPLATE, load_template
    from aicorp.tools.base import ROLE_TOOLS

    t = load_template(DEFAULT_TEMPLATE).get("hr") or {}
    share = float(t.get("budget_share", 0.05))
    return AgentSpec(
        run_id=run_id,
        name="hr",
        role=HR_ROLE,
        team="hr",
        parent_id=None,
        reports_to=OWNER,
        system_prompt=str(t.get("system_prompt") or _DEFAULT_PROMPT).strip(),
        tools=list(ROLE_TOOLS[HR_ROLE]),
        model=settings.model_for_role(HR_ROLE),
        budget_usd=_usd(share * settings.limits.company_budget_usd),
        depth=0,
        protected=True,
    )


def hr_agent(services: "Services", run_id: str) -> AgentSpec | None:
    """The run's HR agent, or None (runs created before V2 have none)."""
    return next((a for a in services.store.list_agents(run_id) if a.role == HR_ROLE), None)


def payroll_numbers(services: "Services", run_id: str) -> dict[str, object]:
    """Deterministic payroll: spend and budget per team and per agent, top spenders,
    idle/retired agents, freeze state, company spend vs cap."""
    store, ledger = services.store, services.ledger
    run = store.get_run(run_id)
    agents = store.list_agents(run_id)
    spend = store.spend_by_agent(run_id)
    cap = float(run.company_budget_usd)
    spent = float(ledger.company_spent(run_id))

    per_agent: list[dict[str, object]] = [
        {
            "name": a.name,
            "role": a.role,
            "team": a.team,
            "status": a.status,
            "spent_usd": _usd(spend.get(a.id, 0.0)),
            "budget_usd": _usd(a.budget_usd),
        }
        for a in agents
    ]
    teams: dict[str, dict[str, object]] = {}
    for team in dict.fromkeys(a.team for a in agents):  # first-seen order
        teams[team] = {
            "spent_usd": _usd(ledger.team_spent(run_id, team)),
            "budget_usd": _usd(ledger.team_budget(run_id, team)),
            "agents": sum(1 for a in agents if a.team == team and a.status != "retired"),
        }
    spenders = sorted(
        ((a.name, _usd(spend.get(a.id, 0.0))) for a in agents if spend.get(a.id, 0.0) > 0),
        key=lambda p: -p[1],
    )
    return {
        "superstep": run.superstep,
        "company": {
            "spent_usd": _usd(spent),
            "cap_usd": _usd(cap),
            "fraction": round(spent / cap, 4) if cap > 0 else 0.0,
        },
        "hiring_frozen": run.hiring_frozen,
        "teams": teams,
        "agents": per_agent,
        "top_spenders": [{"name": n, "spent_usd": s} for n, s in spenders[:TOP_SPENDERS]],
        "idle": [a.name for a in agents if a.status == "idle"],
        "retired": [a.name for a in agents if a.status == "retired"],
    }


def _report_messages(hr: AgentSpec, numbers: dict[str, object]) -> list[BaseMessage]:
    return [
        SystemMessage(content=hr.system_prompt),
        HumanMessage(
            content="Payroll numbers (JSON, computed by policy code):\n"
            f"{json.dumps(numbers, indent=1)}\n\n"
            "Write a short payroll report for the owner (at most 8 lines): spend per team, "
            "top spenders, idle or retired agents, freeze state. Use only these numbers; "
            "do not recommend hires or retirements."
        ),
    ]


def _final_already_reported(services: "Services", run_id: str) -> bool:
    return any(e.payload.get("final")
               for e in services.store.events.query(run_id, types=[EventType.HR_REPORT]))


def maybe_payroll_report(services: "Services", run_id: str, superstep: int, *,
                         final: bool = False) -> str | None:
    """Every settings.payroll_every_supersteps supersteps (and once when final=True):
    payroll_numbers -> one governed_call as the HR agent to write a short report ->
    emit hr.report (payload: numbers + text). If the HR agent is out of budget, emit
    the report with the numbers only. Returns the report text, or None if not due."""
    every = services.settings.payroll_every_supersteps
    if final:
        if _final_already_reported(services, run_id):
            return None
    elif every <= 0 or superstep <= 0 or superstep % every != 0:
        return None
    hr = hr_agent(services, run_id)
    if hr is None:
        return None
    numbers = payroll_numbers(services, run_id)
    text = ""
    with spans.work_span(services.store.events, run_id, "hr_payroll", agent=hr,
                         superstep=superstep) as span:
        try:
            resp = governed_call(services, hr, _report_messages(hr, numbers), [], kind="hr_report")
            content = resp.message.content
            text = content_text(content).strip()
        except (Halted, TurnAborted) as exc:
            # Out of budget (or killed): the numbers still go out, without prose.
            _log.info("hr report without text for run %s: %s", run_id, exc.reason)
            span.fail("aborted", outcome=f"numbers only ({exc.reason})")
        services.store.events.emit(
            run_id, EventType.HR_REPORT, hr.id, target_id=OWNER,
            payload={"superstep": superstep, "final": final, "numbers": numbers, "text": text},
        )
    return text
