"""LangGraph StateGraph. S3 Runtime implements. Part C 2.4.

Nodes: ceo_plan -> human_gate (interrupt) -> apply_org -> dispatcher <-> agent_turn (Send,
parallel) ... -> tester_branch -> finish. The graph is fixed; agents are rows.

Budget pause (2026-12-03, settings.budget_pause): where running out of money used to end
the run (the company cap anywhere; the CEO's budget in planning; the tester's budget; the
agents with work all out of budget), the node goes to budget_gate instead. budget_gate
interrupts with {"kind": "budget_topup", ...}; the owner answers {"add_usd": x} (top up,
then back to the node that paused) or {"stop": true} (the run fails as before).

Routing uses Command(goto=..., update=...) (verified against langgraph 1.2.22: a node may
return Command(goto=[Send(...), ...]) to fan out; parallel Send targets run in one
superstep on separate threads, and the static edge agent_turn -> dispatcher triggers the
dispatcher once after all of them finish). State holds pointers only; content lives in
the store.
"""

from __future__ import annotations

import logging
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from aicorp.errors import Halted, TurnAborted
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import OWNER, SYSTEM, OrgProposal
from aicorp.governance import policies
from aicorp.governance import topup
from aicorp.meetings import meeting as meetings
from aicorp.roles import ceo as ceo_role
from aicorp.roles import hr as hr_role
from aicorp.roles import templates_store
from aicorp.roles import tester as tester_role
from aicorp.runtime.agent_turn import run_agent_turn
from aicorp.runtime.dispatcher import dispatch, pause_for_budget
from aicorp.runtime.llm import governed_call
from aicorp.runtime.run_ops import (
    TERMINAL,
    agent_by_role,
    end_run,
    latest_event,
    phase_for,
    run_settings,
    stop_reason,
)
from aicorp.runtime.state import AgentTurnInput, CompanyState
from aicorp.services import Services

_log = logging.getLogger(__name__)


def build_graph(services: Services, checkpointer: Any) -> Any:
    """Return the compiled graph (CompanyState) with the given checkpointer."""
    store = services.store
    settings = services.settings

    def _halt(run_id: str, exc: Halted | TurnAborted, *, prefix: str = "") -> Command:
        status, reason = stop_reason(services, run_id) or ("failed", prefix + exc.reason)
        end_run(services, run_id, status, reason)
        return Command(goto="finish", update={"phase": phase_for(status)})

    def _fail(run_id: str, reason: str) -> Command:
        end_run(services, run_id, "failed", reason)
        return Command(goto="finish", update={"phase": "done"})

    def _killed(run_id: str) -> Command:
        end_run(services, run_id, "halted", "killswitch")
        return Command(goto="finish", update={"phase": "halted"})

    def _pause(run_id: str, exc: Halted | TurnAborted, resume: str, *,
               agent_reason: str | None = None, role: str | None = None) -> Command | None:
        """Budget pause instead of a halt, when it applies: the company cap (Halted), or
        the budget of the agent with `role` running out (TurnAborted). None = halt."""
        if not settings.budget_pause or store.is_killed(run_id):
            return None
        if isinstance(exc, Halted) and exc.reason == "company_budget_exceeded":
            return pause_for_budget("company_cap", resume, [])
        if (isinstance(exc, TurnAborted) and exc.reason == "agent_budget_exceeded"
                and agent_reason and role):
            agent = agent_by_role(services, run_id, role)
            if agent is not None:
                return pause_for_budget(agent_reason, resume, [agent.id])
        return None

    # ---- ceo_plan -----------------------------------------------------------------
    def ceo_plan(state: CompanyState) -> Command:
        run_id = state["run_id"]
        run = store.get_run(run_id)
        ceo = agent_by_role(services, run_id, "ceo")
        if ceo is None:
            return _fail(run_id, "no_ceo")
        proposal: OrgProposal | None = None
        try:
            if run.template == "auto":  # V3: the CEO picks the template from the prompt
                try:
                    name, why = ceo_role.select_template(services, run.goal, run_id=run_id)
                except NotImplementedError:  # Phase 0 stub until V3 S3 merges
                    name, why = "code_company", "default (selection not available)"
                run = store.set_run_template(run_id, name, actor_id=ceo.id, reason=why)
            template = templates_store.resolve_template(services, run.template)
            template = {**template, "handbook_lessons": _lessons(run)}  # V6 S3 hook
            base: list[BaseMessage] = list(ceo_role.build_plan_messages(run.goal, template))
            tools = [ceo_role.propose_org_tool_schema()]
            messages = base
            for _attempt in range(2):  # one retry on an invalid proposal
                resp = governed_call(services, ceo, messages, tools)
                try:
                    proposal = ceo_role.parse_proposal(resp.message, template)
                    break
                except ValueError as exc:
                    messages = [
                        *base,
                        HumanMessage(
                            content="Your previous reply was not a valid propose_org call: "
                            f"{str(exc)[:500]}. Call propose_org exactly once."
                        ),
                    ]
        except (Halted, TurnAborted) as exc:
            return (_pause(run_id, exc, "ceo_plan", agent_reason="ceo_out_of_budget",
                           role="ceo")
                    or _halt(run_id, exc))
        except FileNotFoundError:
            return _fail(run_id, "unknown_template")
        except Exception as exc:  # noqa: BLE001 - e.g. a provider 401: fail, don't escape
            _log.exception("ceo_plan failed for run %s", run_id, extra={"run_id": run_id})
            return _fail(run_id, _runtime_error(exc))
        if proposal is None:
            return _fail(run_id, "invalid_proposal")
        store.events.emit(run_id, EventType.ORG_PROPOSED, ceo.id, payload=proposal.model_dump())
        _emit_forecast(run, proposal)  # V6 S2 hook: org.forecast, shown at approval
        # No event of its own: org.proposed covers this transition (store contract).
        store.set_run_status(run_id, "awaiting_approval", actor_id=ceo.id)
        return Command(goto="human_gate", update={"phase": "planning"})

    def _lessons(run: Any) -> list[str]:
        try:
            from aicorp.roles import handbook

            return list(handbook.lessons_for(services, run.goal, run.template))
        except Exception:  # noqa: BLE001 - the handbook must never block planning
            _log.warning("handbook lookup failed for run %s", run.id, exc_info=True)
            return []

    def _emit_forecast(run: Any, proposal: OrgProposal) -> None:
        try:
            from aicorp.economics.forecast import forecast_org

            fc = forecast_org(services, run, proposal)
            if fc is not None:
                store.events.emit(run.id, EventType.ORG_FORECAST, SYSTEM,
                                  payload=fc.model_dump())
        except Exception:  # noqa: BLE001 - a forecast must never block approval
            _log.warning("forecast failed for run %s", run.id, exc_info=True)

    # ---- human_gate ---------------------------------------------------------------
    def human_gate(state: CompanyState) -> Command:
        run_id = state["run_id"]
        proposed = latest_event(services, run_id, EventType.ORG_PROPOSED)
        if proposed is None:
            return _fail(run_id, "no_proposal")
        # This node re-runs from the top on resume, so emit human.interrupt only once.
        asked = store.events.query(
            run_id, types=[EventType.HUMAN_INTERRUPT], after_seq=proposed.seq or 0
        )
        forecast = latest_event(services, run_id, EventType.ORG_FORECAST)
        if not asked:
            payload: dict[str, Any] = {"kind": "org_approval", "proposal_event_id": proposed.id}
            if forecast is not None:  # V6: the UI shows it in the approval dialog
                payload["forecast"] = forecast.payload
            store.events.emit(
                run_id, EventType.HUMAN_INTERRUPT, SYSTEM, target_id=OWNER, payload=payload,
            )
        answer = interrupt({"kind": "org_approval", "proposal": proposed.payload,
                            "forecast": forecast.payload if forecast else None})
        if isinstance(answer, dict):
            approved = bool(answer.get("approved", False))
            note = str(answer.get("note", "") or "")
        else:
            approved, note = bool(answer), ""
        store.events.emit(
            run_id, EventType.HUMAN_REPLY, OWNER, payload={"approved": approved, "note": note}
        )
        # Killed while waiting for the owner: the kill wins over the answer.
        if store.is_killed(run_id):
            return _killed(run_id)
        if not approved:
            store.events.emit(run_id, EventType.ORG_REJECTED, OWNER, payload={"note": note})
            end_run(services, run_id, "failed", "rejected_by_owner", actor_id=OWNER)
            return Command(goto="finish", update={"phase": "done"})
        return Command(goto="apply_org")

    # ---- apply_org ----------------------------------------------------------------
    def apply_org(state: CompanyState) -> Command:
        run_id = state["run_id"]
        if store.is_killed(run_id):
            return _killed(run_id)
        try:
            return _apply_org(run_id)
        except Exception as exc:  # noqa: BLE001 - fail the run, don't escape the graph
            _log.exception("apply_org failed for run %s", run_id, extra={"run_id": run_id})
            return _fail(run_id, _runtime_error(exc))

    def _apply_org(run_id: str) -> Command:
        proposed = latest_event(services, run_id, EventType.ORG_PROPOSED)
        ceo = agent_by_role(services, run_id, "ceo")
        if proposed is None or ceo is None:
            return _fail(run_id, "no_proposal")
        if any(a.id != ceo.id for a in store.list_agents(run_id)):
            # Resumed twice (two racing approvals): the org is already applied and the
            # other invocation is driving the run. Do not hire again or double-dispatch.
            _log.warning("org already applied for run %s; not re-creating agents", run_id,
                         extra={"run_id": run_id})
            return Command(goto=END)
        proposal = OrgProposal.model_validate(proposed.payload)
        run = store.approve_org(run_id, proposal, actor_id=OWNER)
        rs = run_settings(settings, run)
        for spec in ceo_role.team_agent_specs(run_id, proposal, ceo, rs):
            store.add_agent(spec, actor_id=ceo.id)
        # The tester sits outside the CEO subtree whatever the factory returns.
        template = templates_store.resolve_template(services, run.template)
        tester = ceo_role.tester_agent_spec(run_id, rs, template).model_copy(
            update={"protected": True, "parent_id": None, "reports_to": OWNER, "depth": 0}
        )
        store.add_agent(tester, actor_id=SYSTEM)
        # V2: one HR agent per company, protected and outside the CEO subtree.
        # The CEO cannot name a seat "hr" (reserved), but if the name is taken anyway the run
        # goes on without an HR agent rather than crashing on the duplicate.
        try:
            hr = hr_role.hr_agent_spec(run_id, rs).model_copy(
                update={"protected": True, "parent_id": None, "reports_to": OWNER, "depth": 0}
            )
            if store.get_agent_by_name(run_id, hr.name) is not None:
                _log.warning("HR agent not added for run %s: name %r is taken", run_id,
                             hr.name, extra={"run_id": run_id})
            else:
                store.add_agent(hr, actor_id=SYSTEM)
        except NotImplementedError:  # Phase 0 stub until V2 S2 HR merges
            pass
        except ValueError:  # duplicate name raced in: same outcome as above
            _log.warning("HR agent not added for run %s: duplicate name", run_id,
                         extra={"run_id": run_id})
        criteria = "\n".join(f"- {c}" for c in proposal.acceptance_criteria)
        store.send_memo(
            Memo(
                run_id=run_id, kind="task", from_id=OWNER, to_id=ceo.id,
                subject=f"Deliver: {run.goal[:80]}",
                body=f"Goal: {run.goal}\n\nApproved spec:\n{proposal.spec}\n\n"
                f"Acceptance criteria:\n{criteria}\n\nTest command: {proposal.test_command}",
            )
        )
        return Command(goto="tester_prepare", update={"phase": "building"})

    # ---- tester_prepare (V3) ------------------------------------------------------
    def tester_prepare(state: CompanyState) -> Command:
        """The independent tester writes acceptance tests from the frozen spec before the
        team builds (visible subset in the workspace, hidden subset outside it).
        V3 fix: every failure still leaves a test.prepared event (payload error=<reason>,
        no files), so it is in the event log and a code verdict later fails for lack of an
        acceptance suite instead of passing silently."""
        run_id = state["run_id"]
        try:
            tester_role.prepare_tests(services, run_id)
        except NotImplementedError:  # Phase 0 stub until V3 S2 merges
            tester_role.record_prepare_failure(services, run_id, "not_implemented")
        except (Halted, TurnAborted) as exc:
            paused = _pause(run_id, exc, "tester_prepare", agent_reason="tester_out_of_budget",
                            role="tester")
            if paused is not None:  # prepared again after the top-up
                return paused
            tester_role.record_prepare_failure(services, run_id, f"tester_{exc.reason}")
            return _halt(run_id, exc, prefix="tester_")
        except Exception as exc:  # noqa: BLE001 - a broken preparation must not kill the run
            _log.exception("tester_prepare failed for run %s", run_id, extra={"run_id": run_id})
            tester_role.record_prepare_failure(services, run_id, _runtime_error(exc))
        return Command(goto="dispatcher")

    # ---- dispatcher / agent_turn ----------------------------------------------------
    def dispatcher(state: CompanyState) -> Command:
        run_id = state["run_id"]
        # V3: a milestone meeting comes before more work (or before the tester).
        if stop_reason(services, run_id) is None and services.settings.meeting_triggers:
            trigger: str | None = None
            try:
                trigger = meetings.due_trigger(services, run_id)
            except NotImplementedError:  # Phase 0 stub until V3 S1 merges
                trigger = None
            except Exception:  # noqa: BLE001
                _log.exception("meeting trigger check failed for run %s", run_id)
            if trigger:
                return Command(goto="meeting_node",
                               update={"meeting": {"trigger": trigger}, "phase": "meeting"})
        return dispatch(services, state)

    # ---- meeting_node (V3) ----------------------------------------------------------
    def meeting_node(state: CompanyState) -> Command:
        """One round per execution: participants speak, then ONE interrupt() for the
        owner's seat. The node re-runs from the top on resume, so every meetings.* call is
        idempotent. After max_rounds the CEO writes the decision; back to the dispatcher."""
        run_id = state["run_id"]
        m = dict(state.get("meeting") or {})
        try:
            info = meetings.open_meeting(services, run_id, m["trigger"])
            rnd = int(m.get("round", 1))
            meetings.run_round(services, run_id, info.id, rnd)
            prompt = meetings.human_seat_prompt(services, run_id, info.id, rnd)
        except (Halted, TurnAborted) as exc:
            return _pause(run_id, exc, "meeting_node") or _halt(run_id, exc)
        except NotImplementedError:
            return Command(goto="dispatcher", update={"meeting": None})
        answer = interrupt(prompt)
        if store.is_killed(run_id):
            return _killed(run_id)
        try:
            meetings.record_human(services, run_id, info.id, rnd, answer)
            if rnd >= info.max_rounds:
                meetings.close_meeting(services, run_id, info.id)
                return Command(goto="dispatcher", update={"meeting": None, "phase": "building"})
        except (Halted, TurnAborted) as exc:
            return _pause(run_id, exc, "meeting_node") or _halt(run_id, exc)
        return Command(goto="meeting_node",
                       update={"meeting": {**m, "id": info.id, "round": rnd + 1}})

    def agent_turn(inp: AgentTurnInput) -> dict[str, Any]:
        line = run_agent_turn(services, inp["run_id"], inp["agent_id"], inp.get("superstep"))
        return {"turn_log": [line]}

    # ---- hr_check (V2) ------------------------------------------------------------
    def hr_check(state: CompanyState) -> dict[str, Any]:
        """After every superstep: deterministic HR policies, then a payroll report when due.
        HR never stops the run; its failures are logged, not raised."""
        run_id = state["run_id"]
        superstep = state.get("superstep", 0)
        try:
            policies.apply_hr_policies(services, run_id, superstep)
        except NotImplementedError:  # Phase 0 stub until V2 S2 HR merges
            pass
        except Exception:  # noqa: BLE001
            _log.exception("hr policies failed for run %s", run_id)
        try:
            hr_role.maybe_payroll_report(services, run_id, superstep)
        except (Halted, TurnAborted, NotImplementedError):
            pass
        except Exception:  # noqa: BLE001
            _log.exception("payroll report failed for run %s", run_id)
        return {}

    # ---- tester_branch ------------------------------------------------------------
    def tester_branch(state: CompanyState) -> Command:
        run_id = state["run_id"]
        try:
            verdict = tester_role.run_tester(services, run_id)
        except Halted as exc:
            return _pause(run_id, exc, "tester_branch") or _halt(run_id, exc)
        except TurnAborted as exc:
            return (_pause(run_id, exc, "tester_branch", agent_reason="tester_out_of_budget",
                           role="tester")
                    or _halt(run_id, exc, prefix="tester_"))
        except Exception:  # noqa: BLE001 - surface as a failed run, not a crash
            _log.exception("tester failed for run %s", run_id)
            return _fail(run_id, "tester_error")
        evt = latest_event(services, run_id, EventType.TEST_VERDICT)
        update: dict[str, Any] = {"last_verdict_id": evt.id if evt else None}
        if verdict.passed:
            end_run(services, run_id, "finished", None)
            return Command(goto="finish", update={**update, "phase": "done"})
        # One attempt plus up to max_tester_retries retries.
        if store.get_run(run_id).tester_attempts > settings.limits.max_tester_retries:
            end_run(services, run_id, "failed", "tester_retries_exhausted")
            return Command(goto="finish", update={**update, "phase": "done"})
        # The tester already memoed the CEO with the failures; back to work.
        store.clear_done(run_id)
        return Command(goto="dispatcher", update={**update, "phase": "building"})

    # ---- budget_gate (budget pause, 2026-12-03) ------------------------------------
    def budget_gate(state: CompanyState) -> Command:
        """Ask the owner to add money or stop. Re-runs from the top on resume, so the
        human.interrupt is emitted once per pause and a top-up happens once."""
        run_id = state["run_id"]
        info = dict(state.get("budget_pause") or {})
        reason = str(info.get("reason") or "company_cap")
        if reason not in topup.STOP_REASON:
            reason = "company_cap"
        resume = str(info.get("resume") or "dispatcher")
        if resume not in BUDGET_RESUME:
            resume = "dispatcher"
        agent_ids = [str(i) for i in info.get("agent_ids") or []]
        if store.is_killed(run_id):
            return _killed(run_id)
        asked = _open_owner_prompt(run_id)
        if asked is None or asked.payload.get("kind") != "budget_topup":
            payload = topup.pause_payload(services, run_id, reason, agent_ids)
            asked = store.events.emit(run_id, EventType.HUMAN_INTERRUPT, SYSTEM,
                                      target_id=OWNER, payload=payload)
        answer = interrupt(asked.payload)
        add: Any = answer.get("add_usd") if isinstance(answer, dict) else None
        stop = (not isinstance(answer, dict)) or bool(answer.get("stop")) or add is None
        store.events.emit(run_id, EventType.HUMAN_REPLY, OWNER, payload={
            "kind": "budget_topup", "add_usd": None if stop else add, "stop": stop})
        if store.is_killed(run_id):
            return _killed(run_id)
        if stop:
            end_run(services, run_id, "failed", topup.STOP_REASON[reason], actor_id=OWNER)
            return Command(goto="finish", update={"phase": "done", "budget_pause": None})
        done = store.events.query(run_id, types=[EventType.BUDGET_TOPPED_UP],
                                  after_seq=asked.seq or 0)
        if not done:  # a replayed node must not top up twice
            try:
                topup.top_up(services, run_id, float(add), agent_ids)
            except (TypeError, ValueError) as exc:
                _log.warning("budget top-up refused for run %s: %s", run_id, exc,
                             extra={"run_id": run_id})
                end_run(services, run_id, "failed", topup.STOP_REASON[reason],
                        actor_id=OWNER)
                return Command(goto="finish", update={"phase": "done", "budget_pause": None})
        return Command(goto=resume, update={"budget_pause": None})

    def _open_owner_prompt(run_id: str) -> Any:
        """The latest human.interrupt if no human.reply came after it, else None."""
        events = store.events.query(
            run_id, types=[EventType.HUMAN_INTERRUPT, EventType.HUMAN_REPLY])
        if events and events[-1].type == EventType.HUMAN_INTERRUPT:
            return events[-1]
        return None

    # ---- finish -------------------------------------------------------------------
    def finish(state: CompanyState) -> dict[str, Any]:
        run_id = state["run_id"]
        run = store.get_run(run_id)
        if run.status not in TERMINAL:
            run = end_run(services, run_id, "failed", "ended_without_status")
        if services.sandboxes is not None:  # V3: stop the run's container
            try:
                services.sandboxes.close(run_id)
            except Exception:  # noqa: BLE001
                _log.warning("sandbox close failed for run %s", run_id, exc_info=True)
        # Required output: what the tester really ran (written by AI Corp, never raises).
        from aicorp.roles.report import write_verified_report

        write_verified_report(services, run_id)
        try:
            services.workspaces.get(run_id).commit(f"run {run.status}", author=SYSTEM)
        except Exception:  # noqa: BLE001 - a missing workspace must not crash finish
            _log.warning("final workspace commit failed for run %s", run_id, exc_info=True)
        backup = getattr(services, "backup", None)
        if backup is not None:  # the final upload (none after the kill switch); never raises
            backup.backup(run_id, "run end")
        # V6: lessons learned for the company handbook (never fails finish).
        try:
            from aicorp.roles import handbook

            handbook.write_lessons(services, run_id)
        except Exception:  # noqa: BLE001 - Halted/TurnAborted included
            _log.warning("handbook lessons failed for run %s", run_id, exc_info=True)
        # V2: the final HR payroll report (once per run; never fails finish).
        try:
            hr_role.maybe_payroll_report(services, run_id, run.superstep, final=True)
        except Exception:  # noqa: BLE001 - Halted/TurnAborted included
            _log.warning("final payroll report failed for run %s", run_id, exc_info=True)
        return {"phase": phase_for(run.status)}

    g = StateGraph(CompanyState)
    g.add_node("ceo_plan", ceo_plan, destinations=("human_gate", "finish", "budget_gate"))
    g.add_node("human_gate", human_gate, destinations=("apply_org", "finish"))
    g.add_node("apply_org", apply_org, destinations=("tester_prepare", "finish", END))
    g.add_node("tester_prepare", tester_prepare,
               destinations=("dispatcher", "finish", "budget_gate"))
    g.add_node("dispatcher", dispatcher,
               destinations=("agent_turn", "tester_branch", "meeting_node", "finish",
                             "budget_gate"))
    g.add_node("meeting_node", meeting_node,
               destinations=("meeting_node", "dispatcher", "finish", "budget_gate"))
    g.add_node("agent_turn", agent_turn)
    g.add_node("tester_branch", tester_branch,
               destinations=("dispatcher", "finish", "budget_gate"))
    g.add_node("budget_gate", budget_gate, destinations=(*BUDGET_RESUME, "finish"))
    g.add_node("finish", finish)
    g.add_edge(START, "ceo_plan")
    g.add_node("hr_check", hr_check)
    g.add_edge("agent_turn", "hr_check")
    g.add_edge("hr_check", "dispatcher")
    g.add_edge("finish", END)
    return g.compile(checkpointer=checkpointer)


# Nodes a budget pause can go back to after a top-up.
BUDGET_RESUME: tuple[str, ...] = ("dispatcher", "ceo_plan", "tester_prepare", "meeting_node",
                                  "tester_branch")


def _runtime_error(exc: BaseException) -> str:
    return f"runtime_error:{type(exc).__name__}"


def graph_config(services: Services, run_id: str) -> dict[str, Any]:
    """thread_id == run_id. The recursion limit sits well above our own superstep limit
    (each superstep is two graph steps, plus tester rounds), so ours always fires first."""
    limit = 6 * services.settings.limits.max_supersteps + 100  # V3: meetings add steps
    return {"configurable": {"thread_id": run_id}, "recursion_limit": limit}
