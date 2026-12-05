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

V3 fix (before-delivery meeting): once done is declared the tester normally runs next, but
when a before_delivery meeting has closed its decision must be acted on first:
1. decision memo unread -> the CEO (only) takes a turn to read it (skipped if the gate
   would abort the CEO's turn, so this cannot loop);
2. if, after reading it, the CEO assigned work (sent a memo) and did not declare done
   again, delivery is put ON HOLD once per run: done_declared is cleared and the CEO gets
   a system status memo (its memo.sent event records the change) saying to declare done
   again when the work is finished; the team then works as usual;
3. otherwise (or once the hold was used) the tester runs.
Every step is bounded: the meeting fires once per run, the hold happens at most once, and
max_supersteps / the stall nudges still apply.
"""

from __future__ import annotations

from langgraph.types import Command, Send

from aicorp.errors import Halted, TurnAborted
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import SYSTEM
from aicorp.runtime import factory, modes
from aicorp.runtime import tasks as tasks_mod
from aicorp.runtime.run_ops import agent_by_role, end_run, phase_for, stop_reason
from aicorp.runtime.state import AgentTurnInput, CompanyState
from aicorp.services import Services

NUDGE_SUBJECT = "Status check: nobody has work"
NUDGE_BODY = (
    "No agent has unread memos and the deliverable has not been declared done. "
    "Assign the next task with send_memo, or call declare_done if the work is complete."
)
HOLD_SUBJECT = "Delivery on hold: finish the follow-up work first"
HOLD_BODY = (
    "After the before-delivery meeting you assigned more work, so the delivery is on hold "
    "and the tester has not started. When that work is finished, call declare_done again."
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

    fac = factory.is_factory(services, run_id)
    if fac or modes.work_mode(services, run_id).tasks:
        return _dispatch_tasks(services, state, run_id, superstep, fac=fac)

    if store.get_run(run_id).done_declared:
        step = _before_delivery_step(services, run_id)
        if step is None:
            return Command(goto="tester_branch",
                           update={"superstep": superstep, "phase": "testing"})
        if step != "hold":  # the CEO reads the meeting's decision first
            return _fan_out(run_id, [step], superstep, 0)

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


TASKS_NUDGE_SUBJECT = "Status check: tasks are waiting"
TASKS_NUDGE_BODY = (
    "Nobody is working, but the task board still has open tasks. Assign every task that is "
    "'todo' with assign_task, or re-assign a task whose builder is stuck."
)


def _dispatch_tasks(services: Services, state: CompanyState, run_id: str,
                    superstep: int, *, fac: bool = False) -> Command:
    """Tasks mode: in one superstep, the tester prepares tests for new tasks and tests
    every task whose builder called task_done, while every agent with memos works. When the
    whole board is finished and nobody has work, the owner reviews it (tasks_review)."""
    from aicorp.roles import tester as tester_role

    if fac:  # software factory: code hands ready tasks to free builders
        factory.check_loops(services, run_id)
        factory.auto_assign(services, run_id, ready=lambda t: tester_role.task_tests_prepared(
            services, run_id, t.id))
    board = tasks_mod.board(services, run_id)
    prepare = [t.id for t in board if t.status not in ("passed", "failed")
               and not tester_role.task_tests_prepared(services, run_id, t.id)]
    test = [t.id for t in board if t.status == "testing" and t.id not in prepare]
    ready = _ready_agents(services, run_id)
    nudges = state.get("idle_nudges", 0)
    sends = [Send("task_prepare", {"run_id": run_id, "task_id": tid, "superstep": superstep})
             for tid in prepare]
    sends += [Send("task_test", {"run_id": run_id, "task_id": tid, "superstep": superstep})
              for tid in test]
    if fac:  # software factory: review tested tasks
        sends += [Send("task_review", {"run_id": run_id, "task_id": t.id,
                                       "superstep": superstep})
                  for t in board if t.status == "reviewing"]
        mergeable = [t.id for t in board if t.status == "merging" and not t.merge_requested]
        if mergeable:  # one node merges them in order: merges never race
            sends.append(Send("task_merge", {"run_id": run_id, "task_ids": mergeable,
                                             "superstep": superstep}))
    if not sends and not ready:
        if fac and factory.awaiting_merge_approval(services, run_id):
            return Command(goto="merge_gate", update={"superstep": superstep,
                                                      "idle_nudges": 0, "phase": "building"})
        if tasks_mod.board_complete(board) and fac:
            return _factory_done(services, run_id, board, superstep)
        if tasks_mod.board_complete(board):
            return Command(goto="tasks_review", update={"superstep": superstep,
                                                        "idle_nudges": 0, "phase": "testing"})
        ceo = agent_by_role(services, run_id, "ceo")
        if ceo is None or nudges >= services.settings.max_idle_nudges:
            end_run(services, run_id, "failed", "stalled")
            return Command(goto="finish", update={"superstep": superstep, "phase": "done"})
        nudges += 1
        services.store.send_memo(Memo(run_id=run_id, kind="status", from_id=SYSTEM,
                                      to_id=ceo.id, subject=TASKS_NUDGE_SUBJECT,
                                      body=TASKS_NUDGE_BODY))
        ready = [ceo.id]
    else:
        nudges = 0
    sends += [Send("agent_turn", AgentTurnInput(run_id=run_id, agent_id=a, superstep=superstep))
              for a in ready]
    return Command(goto=sends, update={"superstep": superstep, "idle_nudges": nudges,
                                       "pending_agent_ids": ready, "phase": "building"})


def _factory_done(services: Services, run_id: str, board: list, superstep: int) -> Command:
    """Every factory task is merged or failed: the final check runs on the merged project
    (team tests + review). No merged task: the run failed."""
    passed = [t for t in board if t.status == "passed"]
    if not passed:
        end_run(services, run_id, "failed", "no_task_passed")
        return Command(goto="finish", update={"superstep": superstep, "phase": "done"})
    store = services.store
    if not store.get_run(run_id).done_declared:
        failed = [t.id for t in board if t.status == "failed"]
        summary = (f"Factory: {len(passed)} of {len(board)} tasks merged"
                   + (f"; failed: {', '.join(failed)}" if failed else ""))
        store.declare_done(run_id, actor_id=SYSTEM, summary=summary)
    return Command(goto="tester_branch", update={"superstep": superstep, "idle_nudges": 0,
                                                 "phase": "testing"})


def _before_delivery_step(services: Services, run_id: str) -> str | None:
    """With done declared: None -> the tester runs; an agent id -> that CEO reads the
    before_delivery decision first; "hold" -> done was withdrawn (see module docstring)."""
    store = services.store
    meeting_ids = {e.id for e in store.events.query(run_id, types=[EventType.MEETING_STARTED])
                   if e.payload.get("trigger") == "before_delivery"}
    if not meeting_ids:
        return None
    decision = next((m for m in store.list_memos(run_id)
                     if m.kind == "decision" and m.thread_id in meeting_ids), None)
    if decision is None:
        return None
    ceo_id = decision.to_id
    if decision.read_at is None:
        return ceo_id if ceo_id in _ready_agents(services, run_id) else None
    if any(m.from_id == SYSTEM and m.thread_id == decision.thread_id
           and m.subject == HOLD_SUBJECT for m in store.list_memos(run_id)):
        return None  # the hold was used once already
    read = [e for e in store.events.query(run_id, types=[EventType.MEMO_READ])
            if e.target_id == decision.id]
    after = (read[0].seq or 0) if read else 0
    later = store.events.query(run_id, types=[EventType.MEMO_SENT, EventType.RUN_DONE_DECLARED],
                               after_seq=after)
    assigned = any(e.type == EventType.MEMO_SENT and e.actor_id == ceo_id for e in later)
    redeclared = any(e.type == EventType.RUN_DONE_DECLARED for e in later)
    if not assigned or redeclared:
        return None
    store.clear_done(run_id)
    store.send_memo(Memo(run_id=run_id, kind="status", from_id=SYSTEM, to_id=ceo_id,
                         subject=HOLD_SUBJECT, body=HOLD_BODY, thread_id=decision.thread_id))
    return "hold"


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
