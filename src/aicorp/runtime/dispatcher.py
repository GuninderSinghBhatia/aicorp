"""Dispatcher node: decides each superstep who works next. Part C 1.3 step 5. S3 Runtime.

V2 (S3 Collaboration): every ACTIVE, non-protected agent with unread memos gets one
agent_turn per superstep, fanned out in parallel with Send. That covers:
- hired agents: hire inserts an active row and sends its first task memo, so the new
  agent is dispatched in the next superstep;
- idle agents: the dispatcher never reactivates anyone. HR's hr_check node (runs after
  every superstep, before the dispatcher) sets an idle agent with unread memos back to
  active; until then its memos wait. Retired agents never take turns;
- protected agents (tester, HR) never take turns here: the tester runs in tester_branch
  and HR acts through hr_check.
"""

from __future__ import annotations

from langgraph.types import Command, Send

from aicorp.errors import Halted, TurnAborted
from aicorp.models.memos import Memo
from aicorp.models.org import SYSTEM
from aicorp.runtime.run_ops import agent_by_role, end_run, phase_for, stop_reason
from aicorp.runtime.state import AgentTurnInput, CompanyState
from aicorp.services import Services

NUDGE_SUBJECT = "Status check: nobody has work"
NUDGE_BODY = (
    "No agent has unread memos and the deliverable has not been declared done. "
    "Assign the next task with send_memo, or call declare_done if the work is complete."
)


def dispatch(services: Services, state: CompanyState) -> Command:
    """Stop (kill switch, company cap, superstep limit, stall), hand off to the tester when
    the CEO declared done, or fan out agent_turn via Send for every agent with unread
    memos (the tester never takes turns here)."""
    store = services.store
    run_id = state["run_id"]

    stop = stop_reason(services, run_id)
    if stop is not None:
        status, reason = stop
        end_run(services, run_id, status, reason)
        return Command(goto="finish", update={"phase": phase_for(status)})

    superstep = state.get("superstep", 0) + 1
    store.set_run_superstep(run_id, superstep)
    if superstep > services.settings.limits.max_supersteps:
        end_run(services, run_id, "failed", "max_supersteps_exceeded")
        return Command(goto="finish", update={"superstep": superstep, "phase": "done"})

    if store.get_run(run_id).done_declared:
        return Command(goto="tester_branch", update={"superstep": superstep, "phase": "testing"})

    ready = _ready_agents(services, run_id)
    nudges = state.get("idle_nudges", 0)
    if ready:
        nudges = 0  # someone has work again: the stall counter starts over
    else:
        ceo = agent_by_role(services, run_id, "ceo")
        if ceo is None or nudges >= services.settings.max_idle_nudges:
            end_run(services, run_id, "failed", "stalled")
            return Command(goto="finish", update={"superstep": superstep, "phase": "done"})
        nudges += 1
        store.send_memo(
            Memo(run_id=run_id, kind="status", from_id=SYSTEM, to_id=ceo.id,
                 subject=NUDGE_SUBJECT, body=NUDGE_BODY)
        )
        ready = [ceo.id]

    return _fan_out(run_id, ready, superstep, nudges)


def _ready_agents(services: Services, run_id: str) -> list[str]:
    """Active, non-protected agents with unread memos that the gate would let work, in
    creation order, without duplicates."""
    store = services.store
    agents = {a.id: a for a in store.list_agents(run_id)}
    ready: list[str] = []
    for agent_id in dict.fromkeys(store.agents_with_unread(run_id)):
        a = agents.get(agent_id)
        if a is None or a.status != "active" or a.protected or a.role == "tester":
            continue
        if _can_take_turn(services, agent_id):
            ready.append(agent_id)
    return ready


def _can_take_turn(services: Services, agent_id: str) -> bool:
    """Memos stay unread when the gate aborts a turn (retired or over budget), so such an
    agent would be dispatched every superstep for nothing. Ask the gate once (it reports
    budget.exceeded / escalates once) and skip the agent if it would abort."""
    try:
        services.gate.check(services.store.get_agent(agent_id))
    except TurnAborted:
        return False
    except Halted:
        return True  # run-level stop: the turn's own gate check ends it, as before
    return True


def _fan_out(run_id: str, ready: list[str], superstep: int, nudges: int) -> Command:
    sends = [
        Send("agent_turn", AgentTurnInput(run_id=run_id, agent_id=agent_id, superstep=superstep))
        for agent_id in ready
    ]
    return Command(
        goto=sends,
        update={
            "superstep": superstep,
            "idle_nudges": nudges,
            "pending_agent_ids": ready,
            "phase": "building",
        },
    )
