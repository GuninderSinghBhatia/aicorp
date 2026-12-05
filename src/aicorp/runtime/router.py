"""Dynamic model routing (docs/superpowers/specs/2026-12-03-dynamic-routing-design.md).

Each LLM call (each agent turn, for agent turns) goes to the cheapest model that can do it
well: a rules rating (simple / medium / hard), optionally refined by RouteLLM's local BERT
router (runtime/routellm_signal.py), moves the agent's own model at most ONE rung on its
ladder (settings.routing_ladders, cheapest first). governed_call then prices the
reservation at the routed model, so the budget cap stays exact.

Routing off, a locked role, or a model on no ladder (the fake model, ChatGPT by default)
behave exactly as before: the agent's own model.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from langchain_core.messages import BaseMessage, HumanMessage
from pydantic import BaseModel

from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec

if TYPE_CHECKING:
    from aicorp.services import Services

Difficulty = Literal["simple", "medium", "hard"]

# Call-site kinds with a fixed rating. "agent_turn" (and any unknown kind) is rated below.
KIND_BASE: dict[str, Difficulty] = {
    "ceo_plan": "hard",
    "tester_prepare": "hard",
    "tester_review": "hard",
    "meeting": "medium",
    "hr_report": "simple",
    "handbook": "simple",
    # The LLM router's own calls (runtime/llm_router.py) stay on the model it picked.
    "triage": "medium",
    "route_rate": "medium",
}
# Roles whose ordinary turns are reasoning-heavy. Role names are free-form (the CEO
# proposes them): matched case-insensitively, anything else is medium.
HARD_ROLES = frozenset({"planner", "architect", "fixer", "debugger"})
_STEP = {"simple": -1, "medium": 0, "hard": 1}
# A memo that reports something broken: the next turn is debugging, not routine work.
_TROUBLE_RE = re.compile(
    r"\b(fail(s|ed|ing|ure|ures)?|reject(s|ed|ion)?|bugs?|broken|regressions?|traceback|"
    r"exceptions?|crash(es|ed)?)\b",
    re.IGNORECASE,
)


@dataclass
class RouteSignals:
    """What is known before the call. Never prompt text in events: `brief` is only scored."""

    kind: str = "agent_turn"
    role: str = ""
    est_tokens_in: int = 0
    n_tools: int = 0
    trouble: bool = False  # inbox carries a test failure, review rejection or bug report
    brief: str = ""  # text for the learned scorer (the turn brief, never a tool result)


class RouteDecision(BaseModel):
    model: str  # the model to call
    default_model: str  # the agent's own model
    difficulty: Difficulty = "medium"
    reason: str = ""  # a fixed phrase, never prompt text
    locked: bool = False
    learned_score: float | None = None
    routed: bool = False  # False: routing did not apply (off, locked, not on a ladder)


def rate(signals: RouteSignals, learned: float | None = None,
         *, small_prompt_tokens: int = 2000, hard_at: float = 0.7,
         simple_at: float = 0.3, label: str = "RouteLLM") -> tuple[Difficulty, str, float | None]:
    """(difficulty, reason, learned score used or None)."""
    if signals.kind in KIND_BASE:
        return KIND_BASE[signals.kind], f"{signals.kind}", None
    if signals.kind != "agent_turn":
        return "medium", "unknown call kind", None
    if signals.trouble:
        return "hard", "inbox reports a failure", None
    if signals.n_tools == 0 and 0 < signals.est_tokens_in < small_prompt_tokens:
        return "simple", "small prompt, no tools", None
    base: Difficulty = "hard" if signals.role.strip().lower() in HARD_ROLES else "medium"
    if learned is not None:
        if learned >= hard_at:
            return "hard", f"{label}: strong model needed", learned
        if learned <= simple_at:
            return "simple", f"{label}: weak model is enough", learned
    return base, f"role {signals.role.strip().lower() or '?'}", learned


def route(services: "Services", agent: AgentSpec, signals: RouteSignals) -> RouteDecision:
    s = services.settings
    keep = RouteDecision(model=agent.model, default_model=agent.model)
    if not s.routing_enabled:
        return keep
    # The panel picks models for "ceo", "tester" and "default" (everyone else): a role with
    # no model of its own is locked by locking "default".
    role = agent.role.strip().lower()
    key = role if role in s.role_models else "default"
    if {role, key} & {r.strip().lower() for r in s.routing_locked_roles}:
        return keep.model_copy(update={"locked": True, "reason": "locked"})
    ladder = ladder_of(s, agent.model)
    if ladder is None:
        return keep

    learned = None
    if signals.kind == "agent_turn" and not signals.trouble and signals.brief:
        learned = _learned_score(services, agent, signals.brief)
    difficulty, reason, used = rate(
        signals, learned, small_prompt_tokens=s.routing_small_prompt_tokens,
        hard_at=s.routing_learned_hard, simple_at=s.routing_learned_simple,
        label="LLM router" if s.routing_learned == "llm" else "RouteLLM")
    step = _STEP[difficulty]
    if _low_budget(services, agent):
        step = -1 if step == 0 else min(step, 0)
        reason += "; low budget"
    i = ladder.index(agent.model)
    target = ladder[max(0, min(len(ladder) - 1, i + step))]
    return RouteDecision(model=target, default_model=agent.model, difficulty=difficulty,
                         reason=reason, learned_score=used, routed=True)


def _learned_score(services: "Services", agent: AgentSpec, brief: str) -> float | None:
    mode = getattr(services.settings, "routing_learned", "off")
    if mode == "llm":
        from aicorp.runtime import llm_router

        return llm_router.turn_score(services, agent, brief)
    if mode == "bert":
        from aicorp.runtime import routellm_signal

        return routellm_signal.strong_win_rate(services.settings, brief)
    return None


def route_call(services: "Services", agent: AgentSpec, messages: Sequence[BaseMessage],
               tools: Sequence[dict[str, Any]], *, kind: str) -> RouteDecision:
    """The decision for one single-call site (CEO plan, tester, HR, meeting...)."""
    return route(services, agent, RouteSignals(
        kind=kind, role=agent.role, est_tokens_in=_est_in(services, messages, tools),
        n_tools=len(tools)))


def route_turn(services: "Services", agent: AgentSpec, inbox: Sequence[Memo],
               messages: Sequence[BaseMessage],
               tools: Sequence[dict[str, Any]]) -> RouteDecision:
    """The decision for one whole agent turn (one turn = one model: the prompt cache keeps
    working across its steps)."""
    return route(services, agent, RouteSignals(
        kind="agent_turn", role=agent.role, est_tokens_in=_est_in(services, messages, tools),
        n_tools=len(tools), trouble=inbox_has_trouble(inbox), brief=_brief(messages)))


def inbox_has_trouble(inbox: Sequence[Memo]) -> bool:
    return any(_TROUBLE_RE.search(f"{m.subject}\n{m.body}") for m in inbox)


def ladder_of(settings: Any, model: str) -> list[str] | None:
    for ladder in settings.routing_ladders:
        if model in ladder:
            return list(ladder)
    return None


def affordable(services: "Services", agent: AgentSpec, usd: float) -> bool:
    """Would a reservation of `usd` succeed right now? No side effects (ledger.reserve
    marks an agent exhausted when it fails, so a step-up must be checked first)."""
    ledger = services.ledger
    agent_free = ledger.agent_remaining(agent) - ledger.agent_reserved(agent.id)
    company_free = ledger.company_remaining(agent.run_id) - ledger.reserved(agent.run_id)
    return usd <= agent_free and usd <= company_free


def _low_budget(services: "Services", agent: AgentSpec) -> bool:
    frac = services.settings.routing_low_budget_fraction
    if agent.budget_usd > 0 and services.ledger.agent_remaining(agent) < frac * agent.budget_usd:
        return True
    try:
        cap = services.store.get_run(agent.run_id).company_budget_usd
    except Exception:  # noqa: BLE001 - no run row (unit tests of single calls)
        return False
    return cap > 0 and services.ledger.company_remaining(agent.run_id) < frac * cap


def _est_in(services: "Services", messages: Sequence[BaseMessage],
            tools: Sequence[dict[str, Any]]) -> int:
    from aicorp.runtime.llm import estimate_usage

    return estimate_usage(messages, tools, services.settings.max_tokens_per_call).tokens_in


def _brief(messages: Sequence[BaseMessage]) -> str:
    from aicorp.runtime.llm import content_text

    for m in reversed(messages):
        if isinstance(m, HumanMessage):
            return content_text(m.content)[:2000]
    return ""
