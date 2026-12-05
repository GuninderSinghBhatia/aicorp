"""LangGraph StateGraph. S3 Runtime implements. Part C 2.4.

Nodes: ceo_plan -> human_gate (interrupt) -> apply_org -> dispatcher <-> agent_turn (Send,
parallel) ... -> tester_branch -> finish. The graph is fixed; agents are rows.

Routing uses Command(goto=..., update=...) (verified against langgraph 1.2.22: a node may
return Command(goto=[Send(...), ...]) to fan out; parallel Send targets run in one
superstep on separate threads, and the static edge agent_turn -> dispatcher triggers the
dispatcher once after all of them finish). State holds pointers only; content lives in
the store.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from aicorp.errors import Halted, TurnAborted
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import OWNER, SYSTEM, OrgProposal, RoleProposal
from aicorp.governance import policies
from aicorp.observability import spans
from aicorp.meetings import meeting as meetings
from aicorp.roles import ceo as ceo_role
from aicorp.roles import personas
from aicorp.roles import hr as hr_role
from aicorp.roles import templates_store
from aicorp.roles import tester as tester_role
from aicorp.runtime import modes
from aicorp.runtime.agent_turn import run_agent_turn
from aicorp.runtime import factory, llm_router
from aicorp.runtime.dispatcher import dispatch
from aicorp.runtime.router import ladder_of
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

SMALL_BUILDER_PROMPT = (
    "You are the builder and you own this project end to end. Read the product brief and "
    "the acceptance criteria in your task memo, decide the layout yourself, build it, run "
    "it, test it, and write a README with install, run and test steps. Do the whole job "
    "this turn; nobody else will add to it."
)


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
            wm = modes.work_mode(services, run_id)
            mode_kw = {} if wm == modes.WorkMode() else {"mode": wm.mode, "style": wm.style}
            # LLM router: size the job and write the product brief (runtime/llm_router.py).
            triaged = _triage(run_id, run.goal, ceo, template)
            # Software factory (runtime/factory.py): medium and large code projects plan a
            # task graph. Decided once; later steps ask factory.is_factory.
            fac = (ceo_role.template_domain(template) == ceo_role.CODE_DOMAIN
                   and factory.decide(services, triaged.size if triaged else None, wm))
            if fac:
                factory.mark(services, run_id, triaged.size if triaged else None)
                mode_kw = {"mode": "factory", "style": "one_shot"}
            # Work modes need the CEO's roadmap or task list: no small-job shortcut for them.
            if triaged is not None and triaged.size == "small" and not mode_kw:
                small = _small_proposal(run_id, ceo, template, triaged)
                if small is not None:
                    return _propose(run, ceo, small, auto=settings.auto_approve_small)
            goal = run.goal
            if triaged is not None:
                goal = (f"{run.goal}\n\nProduct brief from the intake desk (job size: "
                        f"{triaged.size}). Build to this bar:\n"
                        f"{llm_router.brief_text(triaged.brief)}")
            base: list[BaseMessage] = list(ceo_role.build_plan_messages(
                goal, template, **mode_kw))
            tools = [ceo_role.propose_org_tool_schema()]
            messages = base
            for _attempt in range(2):  # one retry on an invalid proposal
                resp = governed_call(services, ceo, messages, tools, kind="ceo_plan")
                try:
                    proposal = ceo_role.parse_proposal(resp.message, template)
                    ceo_role.check_mode_proposal(proposal, mode_kw.get("mode", wm.mode),
                                                 wm.style)
                    break
                except ValueError as exc:
                    proposal = None  # an invalid plan (e.g. a task cycle) is never proposed
                    messages = [
                        *base,
                        HumanMessage(
                            content="Your previous reply was not a valid propose_org call: "
                            f"{str(exc)[:500]}. Call propose_org exactly once."
                        ),
                    ]
        except (Halted, TurnAborted) as exc:
            return _halt(run_id, exc)
        except FileNotFoundError:
            return _fail(run_id, "unknown_template")
        except Exception as exc:  # noqa: BLE001 - e.g. a provider 401: fail, don't escape
            _log.exception("ceo_plan failed for run %s", run_id, extra={"run_id": run_id})
            return _fail(run_id, _runtime_error(exc))
        if proposal is None:
            return _fail(run_id, "invalid_proposal")
        return _propose(run, ceo, proposal)

    def _propose(run: Any, ceo: Any, proposal: OrgProposal, *, auto: bool = False) -> Command:
        run_id = run.id
        store.events.emit(run_id, EventType.ORG_PROPOSED, ceo.id, payload=proposal.model_dump())
        _emit_forecast(run, proposal)  # V6 S2 hook: org.forecast, shown at approval
        # No event of its own: org.proposed covers this transition (store contract).
        store.set_run_status(run_id, "awaiting_approval", actor_id=ceo.id)
        if auto:  # a small run starts at once (settings.auto_approve_small)
            return Command(goto="apply_org", update={"phase": "planning"})
        return Command(goto="human_gate", update={"phase": "planning"})

    def _triage(run_id: str, goal: str, ceo: Any, template: dict[str, Any]) -> Any:
        """None when triage is off or the CEO's model is on no routing ladder (the fake
        model): the run then gets the full company, as before triage existed."""
        if not settings.triage_enabled or ladder_of(settings, ceo.model) is None:
            return None
        if ceo_role.template_domain(template) != ceo_role.CODE_DOMAIN:
            return None
        return llm_router.triage(services, run_id, goal, ceo)

    def _small_proposal(run_id: str, ceo: Any, template: dict[str, Any],
                        triaged: Any) -> OrgProposal | None:
        """One builder seat, the brief as the spec: no CEO planning call."""
        seat = next((r for r in ceo_role._template_seats(template)
                     if str(r.get("role")) == "builder"), None)
        if seat is None:
            return None
        run = store.get_run(run_id)
        rs = run_settings(settings, run)
        tester_budget = ceo_role.tester_agent_spec(run_id, rs, template).budget_usd
        usable = run.company_budget_usd * (1 - settings.budget_reserve_fraction)
        budget = max(round(usable - ceo.budget_usd - tester_budget, 2), 0.01)
        brief = triaged.brief
        criteria = list(brief.acceptance_criteria) or [
            "It installs and runs by following the README steps.",
            "Its tests pass and cover the main features.",
        ]
        tools = [t for t in seat.get("tools", []) if t not in ("hire", "request_retire")]
        return OrgProposal(
            roles=[RoleProposal(
                name=str(seat.get("name") or "builder"), role="builder",
                team=str(seat.get("team") or "engineering"),
                system_prompt=SMALL_BUILDER_PROMPT, tools=tools, budget_usd=budget)],
            spec=llm_router.brief_text(brief), acceptance_criteria=criteria,
            test_command=str(template.get("default_test_command")
                             or OrgProposal.model_fields["test_command"].default))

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
        size = llm_router.run_size(services, run_id)
        asked = store.events.query(run_id, types=[EventType.HUMAN_REPLY])
        run = store.approve_org(run_id, proposal, actor_id=OWNER if asked else SYSTEM)
        rs = run_settings(settings, run)
        wm = modes.work_mode(services, run_id)
        fac = factory.is_factory(services, run_id)
        if fac:
            store.set_agent_tools(ceo.id, modes.tools_for_mode("ceo", ceo.tools, wm,
                                                               factory=True),
                                  actor_id=SYSTEM, reason="software factory run")
        for spec in ceo_role.team_agent_specs(run_id, proposal, ceo, rs):
            spec = spec.model_copy(update={"tools": modes.tools_for_mode(
                spec.role, spec.tools, wm, factory=fac)})
            personas.hire(store, spec, actor_id=ceo.id)
        # The tester sits outside the CEO subtree whatever the factory returns.
        template = templates_store.resolve_template(services, run.template)
        tester = ceo_role.tester_agent_spec(run_id, rs, template).model_copy(
            update={"protected": True, "parent_id": None, "reports_to": OWNER, "depth": 0}
        )
        personas.hire(store, tester, actor_id=SYSTEM)
        # V2: one HR agent per company, protected and outside the CEO subtree.
        # The CEO cannot name a seat "hr" (reserved), but if the name is taken anyway the run
        # goes on without an HR agent rather than crashing on the duplicate.
        # LLM router: small and medium runs have no HR seat.
        if size == "large":
            _add_hr(run_id, rs)
        if wm.versions and proposal.versions:
            modes.start_stage(services, run_id, 0, proposal.versions[0].name)
            subject, body = modes.version_brief(proposal, 0)
            store.send_memo(Memo(run_id=run_id, kind="task", from_id=OWNER, to_id=ceo.id,
                                 subject=subject, body=f"Goal: {run.goal}\n\n{body}"))
            return Command(goto="tester_prepare", update={"phase": "building"})
        if factory.is_factory(services, run_id):
            from aicorp.runtime import tasks as tasks_mod

            tasks_mod.add_proposal_tasks(services, run_id, proposal, actor_id=ceo.id,
                                         factory=True)
            lines = "\n".join(
                f"- {t.id}: {t.title}" + (f" (after {', '.join(t.depends_on)})"
                                          if t.depends_on else "")
                for t in tasks_mod.board(services, run_id))
            store.send_memo(Memo(run_id=run_id, kind="task", from_id=OWNER, to_id=ceo.id,
                                 subject=f"Factory: {len(proposal.tasks)} tasks",
                                 body=factory.factory_brief(run.goal, lines)))
            # Each task gets its own acceptance tests; the final check on the merged
            # project runs the team's test command and the review (no separate suite).
            tester_role.record_prepare_failure(services, run_id,
                                               "skipped: factory run (tests per task)")
            from aicorp.roles import reviewers

            reviewers.ensure_reviewer(services, run_id)
            factory.ensure_main_branch(services, run_id)
            return Command(goto="dispatcher", update={"phase": "building"})
        if wm.tasks:
            from aicorp.runtime import tasks as tasks_mod

            tasks_mod.add_proposal_tasks(services, run_id, proposal, actor_id=ceo.id)
            store.send_memo(Memo(run_id=run_id, kind="task", from_id=OWNER, to_id=ceo.id,
                                 subject=f"Complete {len(proposal.tasks)} tasks",
                                 body=tasks_mod.tasks_brief(services, run_id, run.goal)))
            return Command(goto="dispatcher", update={"phase": "building"})
        criteria = "\n".join(f"- {c}" for c in proposal.acceptance_criteria)
        lead = ceo
        if size == "small":  # one builder: the task goes straight to it
            lead = next((a for a in store.list_agents(run_id) if a.role == "builder"), ceo)
        store.send_memo(
            Memo(
                run_id=run_id, kind="task", from_id=OWNER, to_id=lead.id,
                subject=f"Deliver: {run.goal[:80]}",
                body=f"Goal: {run.goal}\n\nApproved spec:\n{proposal.spec}\n\n"
                f"Acceptance criteria:\n{criteria}\n\nTest command: {proposal.test_command}",
            )
        )
        if size == "small":  # no separate acceptance suite: team tests + review
            tester_role.record_prepare_failure(services, run_id, "skipped: small run")
            return Command(goto="dispatcher", update={"phase": "building"})
        return Command(goto="tester_prepare", update={"phase": "building"})

    def _add_hr(run_id: str, rs: Any) -> None:
        try:
            hr = hr_role.hr_agent_spec(run_id, rs).model_copy(
                update={"protected": True, "parent_id": None, "reports_to": OWNER, "depth": 0}
            )
            if store.get_agent_by_name(run_id, hr.name) is not None:
                _log.warning("HR agent not added for run %s: name %r is taken", run_id,
                             hr.name, extra={"run_id": run_id})
            else:
                personas.hire(store, hr, actor_id=SYSTEM)
        except NotImplementedError:  # Phase 0 stub until V2 S2 HR merges
            pass
        except ValueError:  # duplicate name raced in: same outcome as above
            _log.warning("HR agent not added for run %s: duplicate name", run_id,
                         extra={"run_id": run_id})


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
        if (stop_reason(services, run_id) is None and services.settings.meeting_triggers
                and llm_router.run_size(services, run_id) == "large"):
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
        """Work modes (2026-12-04): meetings are for the agents only. Every round runs and
        the CEO writes the notes in one execution; the owner is never asked. Each
        meetings.* call is idempotent, so a resume from checkpoint repeats nothing.
        A run parked at an owner seat from before this change still has its interrupt in
        the checkpoint; that older path is answered by the "say" action and lands here
        again, where the meeting now simply finishes."""
        run_id = state["run_id"]
        m = dict(state.get("meeting") or {})
        try:
            info = meetings.open_meeting(services, run_id, m["trigger"])
            for rnd in range(1, info.max_rounds + 1):
                meetings.run_round(services, run_id, info.id, rnd)
                if store.is_killed(run_id):
                    return _killed(run_id)
            meetings.close_meeting(services, run_id, info.id)
        except (Halted, TurnAborted) as exc:
            return _halt(run_id, exc)
        except NotImplementedError:
            pass
        return Command(goto="dispatcher", update={"meeting": None, "phase": "building"})

    def agent_turn(inp: AgentTurnInput) -> dict[str, Any]:
        line = run_agent_turn(services, inp["run_id"], inp["agent_id"], inp.get("superstep"))
        return {"turn_log": [line]}

    # ---- tasks mode (work modes) ------------------------------------------------------
    def task_prepare(inp: dict[str, Any]) -> dict[str, Any]:
        """The tester writes one task's acceptance tests (runs beside agent turns)."""
        run_id, task_id = inp["run_id"], inp["task_id"]
        try:
            tester_role.prepare_task_tests(services, run_id, task_id)
        except Halted:
            pass  # the dispatcher's stop check ends the run next superstep
        except TurnAborted as exc:
            tester_role.record_task_prepare_failure(services, run_id, task_id,
                                                    f"tester_{exc.reason}")
        except Exception as exc:  # noqa: BLE001 - one task's tests must not kill the run
            _log.exception("task_prepare failed for %s in run %s", task_id, run_id)
            tester_role.record_task_prepare_failure(services, run_id, task_id,
                                                    _runtime_error(exc))
        return {"turn_log": [f"tester prepared {task_id}"]}

    def task_review(inp: dict[str, Any]) -> dict[str, Any]:
        """Software factory: reviewers judge one tested task's diff (beside agent turns)."""
        from aicorp.roles import reviewers
        from aicorp.runtime import tasks as tasks_mod

        run_id, task_id = inp["run_id"], inp["task_id"]
        try:
            out = reviewers.review_task(services, run_id, task_id)
            line = f"review: {task_id} {'approved' if all(r.approved for r in out) else 'changes asked'}"
        except Halted:
            line = f"review: {task_id} stopped"
        except Exception as exc:  # noqa: BLE001 - TurnAborted included
            # The task passed its tests; a review that cannot run does not block it.
            _log.exception("task_review failed for %s in run %s", task_id, run_id)
            reason = _runtime_error(exc)
            task = tasks_mod.get_task(services, run_id, task_id)
            if task is not None and task.status == "reviewing":
                store.events.emit(run_id, EventType.TASK_REVIEWED, SYSTEM, payload={
                    "task_id": task_id, "approved": True, "attempt": task.attempts + 1,
                    "reviews": [{"specialty": "all", "approved": True, "comments": [],
                                 "skipped": True, "error": reason}]})
                factory.alert_review_skipped(services, run_id, task_id, reason)
            line = f"review: {task_id} skipped ({reason})"
        return {"turn_log": [line]}

    def task_merge(inp: dict[str, Any]) -> dict[str, Any]:
        """Software factory: merge reviewed tasks one after another (one node per
        superstep, so merges never race)."""
        run_id = inp["run_id"]
        lines: list[str] = []
        for task_id in inp["task_ids"]:
            try:
                rep = factory.merge_task(services, run_id, task_id)
            except Halted:
                lines.append(f"merge: {task_id} stopped")
                break
            except Exception as exc:  # noqa: BLE001 - one task's merge must not kill the run
                _log.exception("task_merge failed for %s in run %s", task_id, run_id)
                reason = _runtime_error(exc)
                factory.merge_failed(services, run_id, task_id, reason)
                lines.append(f"merge: {task_id} failed ({reason})")
                continue
            if rep is None:
                lines.append(f"merge: {task_id} waits for the owner")
            elif rep.merged:
                lines.append(f"merge: {task_id} merged")
            else:
                lines.append(f"merge: {task_id} conflicts in {', '.join(rep.conflicts)}")
        return {"turn_log": lines}

    def merge_gate(state: CompanyState) -> Command:
        """Software factory with factory_merge_approval: nothing else can move until the
        owner approves or sends back a task. Answer {"task_id", "approve", "note"}."""
        run_id = state["run_id"]
        waiting = factory.awaiting_merge_approval(services, run_id)
        if not waiting:
            return Command(goto="dispatcher")
        from aicorp.runtime import tasks as tasks_mod

        board = {t.id: t for t in tasks_mod.board(services, run_id)}
        payload = {"kind": "merge_approval",
                   "tasks": [{"id": tid, "title": board[tid].title,
                              "summary": board[tid].summary} for tid in waiting]}
        asks = [e for e in store.events.query(run_id, types=[EventType.HUMAN_INTERRUPT])
                if e.payload.get("kind") == "merge_approval"]
        open_ask = asks[-1] if asks and not store.events.query(
            run_id, types=[EventType.HUMAN_REPLY], after_seq=asks[-1].seq or 0) else None
        if open_ask is None:
            open_ask = store.events.emit(run_id, EventType.HUMAN_INTERRUPT, SYSTEM,
                                         target_id=OWNER, payload=payload)
        answer = interrupt(payload)
        answer = answer if isinstance(answer, dict) else {}
        task_id = str(answer.get("task_id") or "")
        approve = bool(answer.get("approve"))
        note = str(answer.get("note") or "")[:2000]
        if not store.events.query(run_id, types=[EventType.HUMAN_REPLY],
                                  after_seq=open_ask.seq or 0):
            store.events.emit(run_id, EventType.HUMAN_REPLY, OWNER, payload={
                "kind": "merge_approval", "task_id": task_id, "approve": approve})
        if store.is_killed(run_id):
            return _killed(run_id)
        if task_id in factory.awaiting_merge_approval(services, run_id):
            factory.decide_merge(services, run_id, task_id, approve=approve, note=note)
        return Command(goto="dispatcher", update={"phase": "building", "idle_nudges": 0})

    def task_test(inp: dict[str, Any]) -> dict[str, Any]:
        """The tester tests one finished task on a snapshot (runs beside agent turns)."""
        run_id, task_id = inp["run_id"], inp["task_id"]
        try:
            v = tester_role.run_task_test(services, run_id, task_id)
            line = f"tester: {task_id} {'passed' if v.passed else 'failed'}"
        except Halted:
            line = f"tester: {task_id} stopped"
        except Exception as exc:  # noqa: BLE001 - TurnAborted included: the task fails
            _log.exception("task_test failed for %s in run %s", task_id, run_id)
            reason = (f"tester_{exc.reason}" if isinstance(exc, TurnAborted)
                      else _runtime_error(exc))
            store.events.emit(run_id, EventType.TASK_FAILED, SYSTEM,
                              payload={"task_id": task_id, "reason": reason, **(
                                  {"tags": factory.failure_tags(services, run_id, task_id)}
                                  if factory.is_factory(services, run_id) else {})})
            line = f"tester: {task_id} could not be tested ({reason})"
        return {"turn_log": [line]}

    def tasks_review(state: CompanyState) -> Command:
        """Every task is finished: show the board to the owner. Answer {"add": "..."} sends
        the CEO new tasks and the run goes on; {"finish": true} ends it (finished when at
        least one task passed). Idempotent on resume."""
        from aicorp.runtime import tasks as tasks_mod

        run_id = state["run_id"]
        board = tasks_mod.board(services, run_id)
        counts = tasks_mod.summary(board)
        payload = {"kind": "tasks_review", "passed": counts["passed"],
                   "failed": counts["failed"],
                   "tasks": [{"id": t.id, "title": t.title, "status": t.status} for t in board]}
        asks = [e for e in store.events.query(run_id, types=[EventType.HUMAN_INTERRUPT])
                if e.payload.get("kind") == "tasks_review"]
        open_ask = asks[-1] if asks and not store.events.query(
            run_id, types=[EventType.HUMAN_REPLY], after_seq=asks[-1].seq or 0) else None
        if open_ask is None:
            open_ask = store.events.emit(run_id, EventType.HUMAN_INTERRUPT, SYSTEM,
                                         target_id=OWNER, payload=payload)
        answer = interrupt(payload)
        add = str(answer.get("add", "") or "").strip()[:4000] if isinstance(answer, dict) else ""
        if not store.events.query(run_id, types=[EventType.HUMAN_REPLY],
                                  after_seq=open_ask.seq or 0):
            store.events.emit(run_id, EventType.HUMAN_REPLY, OWNER, payload={
                "kind": "tasks_review", "add": add, "finish": not add})
        if store.is_killed(run_id):
            return _killed(run_id)
        if add:
            ceo = agent_by_role(services, run_id, "ceo")
            if ceo is not None:
                store.send_memo(Memo(run_id=run_id, kind="task", from_id=OWNER, to_id=ceo.id,
                                     subject="New tasks from the owner",
                                     body=new_tasks_body(add)))
            return Command(goto="dispatcher", update={"phase": "building", "idle_nudges": 0})
        if counts["passed"]:
            end_run(services, run_id, "finished", None, actor_id=OWNER)
        else:
            end_run(services, run_id, "failed", "no_task_passed", actor_id=OWNER)
        return Command(goto="finish", update={"phase": "done"})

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
            return _halt(run_id, exc)
        except TurnAborted as exc:
            return _halt(run_id, exc, prefix="tester_")
        except Exception:  # noqa: BLE001 - surface as a failed run, not a crash
            _log.exception("tester failed for run %s", run_id)
            return _fail(run_id, "tester_error")
        evt = latest_event(services, run_id, EventType.TEST_VERDICT)
        update: dict[str, Any] = {"last_verdict_id": evt.id if evt else None}
        if verdict.passed:
            if _more_versions(run_id):
                i = modes.current_stage(services, run_id)
                if not any(int(e.payload.get("index", -1)) == i for e in
                           store.events.query(run_id, types=[EventType.STAGE_PASSED])):
                    store.events.emit(run_id, EventType.STAGE_PASSED, SYSTEM, payload={
                        "index": i, "verdict_event_id": evt.id if evt else None})
                return Command(goto="version_review", update={**update, "phase": "testing"})
            end_run(services, run_id, "finished", None)
            return Command(goto="finish", update={**update, "phase": "done"})
        # One attempt plus up to max_tester_retries retries (per version in a versions run).
        if _attempts(run_id) > settings.limits.max_tester_retries:
            end_run(services, run_id, "failed", "tester_retries_exhausted")
            return Command(goto="finish", update={**update, "phase": "done"})
        # The tester already memoed the CEO with the failures; back to work.
        store.clear_done(run_id)
        return Command(goto="dispatcher", update={**update, "phase": "building"})

    def _more_versions(run_id: str) -> bool:
        if not modes.work_mode(services, run_id).versions:
            return False
        proposal = store.get_run(run_id).approved_proposal
        total = len(proposal.versions) if proposal is not None else 0
        return modes.current_stage(services, run_id) < total - 1

    def _attempts(run_id: str) -> int:
        run = store.get_run(run_id)
        if not modes.work_mode(services, run_id).versions:
            return run.tester_attempts
        started = store.events.query(run_id, types=[EventType.STAGE_STARTED])
        after = (started[-1].seq or 0) if started else 0
        return len(store.events.query(run_id, types=[EventType.TEST_VERDICT], after_seq=after))

    # ---- version_review (work modes) ------------------------------------------------
    def version_review(state: CompanyState) -> Command:
        """A version passed and more remain: show it to the owner and wait for the
        go-ahead. Answer {"continue": true, "note": "..."} builds the next version with the
        same team and workspace; {"continue": false} ends the run as finished. Idempotent:
        the node re-runs from the top on resume."""
        run_id = state["run_id"]
        proposal = store.get_run(run_id).approved_proposal
        i = modes.current_stage(services, run_id)
        passed = [e for e in store.events.query(run_id, types=[EventType.STAGE_PASSED])
                  if int(e.payload.get("index", -1)) == i]
        if proposal is None or not passed:
            return _fail(run_id, "no_version_to_review")
        payload = modes.review_payload(services, run_id, proposal, i)
        asked = [e for e in store.events.query(run_id, types=[EventType.HUMAN_INTERRUPT],
                                               after_seq=passed[-1].seq or 0)
                 if e.payload.get("kind") == "version_review"]
        if not asked:
            store.events.emit(run_id, EventType.HUMAN_INTERRUPT, SYSTEM, target_id=OWNER,
                              payload=payload)
            asked = store.events.query(run_id, types=[EventType.HUMAN_INTERRUPT],
                                       after_seq=passed[-1].seq or 0)
        answer = interrupt(payload)
        go = bool(answer.get("continue")) if isinstance(answer, dict) else bool(answer)
        note = str(answer.get("note", "") or "")[:2000] if isinstance(answer, dict) else ""
        if not store.events.query(run_id, types=[EventType.HUMAN_REPLY],
                                  after_seq=asked[-1].seq or 0):
            store.events.emit(run_id, EventType.HUMAN_REPLY, OWNER, payload={
                "kind": "version_review", "index": i, "continue": go, "note": note})
        if store.is_killed(run_id):
            return _killed(run_id)
        if not go:
            end_run(services, run_id, "finished", f"stopped_after_version_{i + 1}",
                    actor_id=OWNER)
            return Command(goto="finish", update={"phase": "done"})
        nxt = i + 1
        store.clear_done(run_id)
        modes.start_stage(services, run_id, nxt, proposal.versions[nxt].name)
        ceo = agent_by_role(services, run_id, "ceo")
        subject, body = modes.version_brief(proposal, nxt, note)
        if ceo is not None and not any(m.subject == subject for m in store.list_memos(run_id)):
            store.send_memo(Memo(run_id=run_id, kind="task", from_id=OWNER, to_id=ceo.id,
                                 subject=subject, body=body))
        return Command(goto="tester_prepare", update={"phase": "building"})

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
        # An "existing folder" project: its work goes back to the owner's repo as a branch
        # (docs/local-workspace.md). Never raises.
        try:
            from aicorp.workspace.local import hand_back

            hand_back(services, run_id, reason=f"run {run.status}", auto=True)
        except Exception:  # noqa: BLE001
            _log.warning("hand-back failed for run %s", run_id, exc_info=True)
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

    # ---- observability: a work span around the nodes that do real work ---------------
    # (docs/observability.md). agent_turn opens its own span (runtime/agent_turn.py);
    # dispatcher, human_gate and hr_check are bookkeeping and stay untraced.
    def _traced(name: str, role: str | None, fn: Callable[[Any], Any]) -> Callable[[Any], Any]:
        @functools.wraps(fn)
        def node(state: Any) -> Any:
            run_id = state["run_id"]
            agent = None
            if role is not None:
                try:
                    agent = agent_by_role(services, run_id, role)
                except Exception:  # noqa: BLE001 - the span is optional, the node is not
                    agent = None
            with spans.work_span(store.events, run_id, name, agent=agent):
                return fn(state)

        return node

    g = StateGraph(CompanyState)
    g.add_node("ceo_plan", _traced("ceo_plan", "ceo", ceo_plan),
               destinations=("human_gate", "finish"))
    g.add_node("human_gate", human_gate, destinations=("apply_org", "finish"))
    g.add_node("apply_org", _traced("apply_org", "ceo", apply_org),
               destinations=("tester_prepare", "finish", END))
    g.add_node("tester_prepare", _traced("tester_prepare", "tester", tester_prepare),
               destinations=("dispatcher", "finish"))
    g.add_node("dispatcher", dispatcher,
               destinations=("agent_turn", "tester_branch", "meeting_node", "finish",
                             "task_prepare", "task_test", "tasks_review", "task_review",
                             "task_merge", "merge_gate"))
    g.add_node("task_prepare", task_prepare)
    g.add_node("task_test", task_test)
    g.add_node("task_review", task_review)
    g.add_edge("task_review", "hr_check")
    g.add_node("task_merge", task_merge)
    g.add_edge("task_merge", "hr_check")
    g.add_node("merge_gate", merge_gate, destinations=("dispatcher", "finish"))
    g.add_node("tasks_review", tasks_review, destinations=("dispatcher", "finish"))
    g.add_edge("task_prepare", "hr_check")
    g.add_edge("task_test", "hr_check")
    g.add_node("meeting_node", _traced("meeting", "ceo", meeting_node),
               destinations=("meeting_node", "dispatcher", "finish"))
    g.add_node("agent_turn", agent_turn)
    g.add_node("tester_branch", _traced("tester_run", "tester", tester_branch),
               destinations=("dispatcher", "finish", "version_review"))
    g.add_node("version_review", version_review, destinations=("tester_prepare", "finish"))
    g.add_node("finish", _traced("finish", None, finish))
    g.add_edge(START, "ceo_plan")
    g.add_node("hr_check", hr_check)
    g.add_edge("agent_turn", "hr_check")
    g.add_edge("hr_check", "dispatcher")
    g.add_edge("finish", END)
    return g.compile(checkpointer=checkpointer)


def new_tasks_body(text: str) -> str:
    """The CEO's memo when the owner adds tasks (review dialog or prompt bar)."""
    return (f"The owner sent new tasks:\n\n{text}\n\nPut each one on the board with "
            "add_tasks (title, spec, acceptance criteria), then hand them out with "
            "assign_task.")


def _runtime_error(exc: BaseException) -> str:
    return f"runtime_error:{type(exc).__name__}"


def graph_config(services: Services, run_id: str) -> dict[str, Any]:
    """thread_id == run_id. The recursion limit sits well above our own superstep limit
    (each superstep is two graph steps, plus tester rounds), so ours always fires first."""
    limit = 6 * services.settings.limits.max_supersteps + 100  # V3: meetings add steps
    return {"configurable": {"thread_id": run_id}, "recursion_limit": limit}
