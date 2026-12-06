"""The generic worker: one bounded turn of any agent. Part C 2.5. S3 Runtime.

Any AgentSpec row runs through this one function; agents differ only by data.
"""

from __future__ import annotations

import logging
from typing import Any

from langchain_core.messages import BaseMessage, ToolMessage

from aicorp.runtime import factory as _factory
from aicorp.observability import spans, tracing
from aicorp.security.untrusted import wrap_tool_result

from aicorp.errors import Halted, TurnAborted
from aicorp.models.memos import Memo
from aicorp.models.org import SYSTEM, AgentSpec
from aicorp.redact import redact
from aicorp.roles import prompts as prompts_role
from aicorp.runtime.llm import governed_call
from aicorp.runtime.router import route_turn
from aicorp.services import Services
from aicorp.tools.base import ToolContext

_log = logging.getLogger(__name__)


def run_agent_turn(
    services: Services, run_id: str, agent_id: str, superstep: int | None = None
) -> str:
    """Run one turn and return a one-line summary for the turn log.

    Never raises for agent-level problems: Halted / TurnAborted end the turn (the
    dispatcher stops the run next superstep if needed), and any other exception is
    reported as a "status" memo from "system" to the agent's manager.
    """
    store = services.store
    agent = store.get_agent(agent_id)
    # At the START of the turn: the memo rate limit counts memos since last_active_at.
    store.touch_agent(agent_id, superstep)
    steps = 0
    with spans.work_span(store.events, run_id, "agent_turn", agent=agent,
                         superstep=superstep) as span:
        try:
            with tracing.span("agent_turn", run_id=run_id, agent_id=agent.id,
                              agent_name=agent.name, role=agent.role):
                steps, outcome = _turn_loop(services, run_id, agent)
        except TurnAborted as exc:
            outcome = f"aborted ({exc.reason})"
            span.fail("aborted", outcome=outcome)
        except Halted as exc:
            outcome = f"halted ({exc.reason})"
            span.fail("halted", outcome=outcome)
        except Exception as exc:  # noqa: BLE001 - one agent's bug must not crash the run
            _log.exception("agent %s turn failed", agent.name, extra={"run_id": run_id})
            outcome = f"error ({type(exc).__name__})"
            span.fail("error", outcome=outcome, exc=exc)
            _report_failure(services, agent, exc)
        finally:
            _commit(services, run_id, agent)
        span.outcome = span.outcome or f"{outcome} after {steps} step(s)"
    return f"{agent.name}: {outcome} after {steps} step(s)"


def _turn_loop(services: Services, run_id: str, agent: AgentSpec) -> tuple[int, str]:
    store = services.store
    # Gate first (Part C 2.5 step 2): an aborted turn must leave the inbox unread.
    services.gate.check(agent)
    inbox = store.unread_memos(agent.id)
    for memo in inbox:
        store.mark_read(memo.id, reader_id=agent.id)
    from aicorp.security.untrusted import flag_memos

    flag_memos(services, run_id, agent, inbox)  # V5: second-order injection via memos
    run = store.get_run(run_id)
    workspace = _factory.workspace_for(services, run_id, agent.id)
    messages: list[BaseMessage] = list(
        prompts_role.build_turn_messages(
            agent,
            run,
            inbox,
            workspace.list_files(),
            services.ledger.agent_remaining(agent),
            roster=store.list_agents(run_id),
        )
    )
    tools = services.tools.schemas_for(agent)
    # Dynamic routing: the model is chosen once for the whole turn (every step keeps it, so
    # the provider's prompt cache keeps working).
    decision = route_turn(services, agent, inbox, messages, tools)
    # Builders work as real Claude Code or Codex sessions in the project folder.
    if (builder := pick_builder(services, agent, decision.model)) is not None:
        from aicorp.runtime import claude_code_builder

        model = (claude_code_builder.builder_model(services, decision.model)
                 if builder is claude_code_builder else decision.model)
        return builder.run_builder_turn(services, run_id, agent, inbox, model)
    max_steps = services.settings.limits.max_steps_per_agent_turn
    for step in range(1, max_steps + 1):
        # V2: re-read the row every step. A hire earlier in this turn carves budget out of
        # this agent (budget.allocated), and governance must see the current allocation.
        agent = store.get_agent(agent.id)
        ctx = ToolContext(services=services, run_id=run_id, agent=agent)
        resp = governed_call(services, agent, messages, tools, decision=decision)
        messages.append(resp.message)
        if not resp.message.tool_calls:
            return step, "replied"
        for call in resp.message.tool_calls:
            args: dict[str, Any] = call.get("args") or {}
            result = services.tools.execute(ctx, call["name"], args)
            messages.append(
                ToolMessage(
                    # V5: tool output is untrusted data for the LLM (security/untrusted.py).
                    content=wrap_tool_result(ctx, call["name"], result.output, result.ok),
                    tool_call_id=call.get("id") or "",
                    status="success" if result.ok else "error",
                )
            )
    return max_steps, "max steps reached"


def pick_builder(services: Services, agent: AgentSpec, model: str) -> Any:
    """The builder module whose CLI session runs this turn (Claude Code for claude-plan: /
    anthropic:, Codex for chatgpt: / openai:), or None for AI Corp's classic tool loop."""
    from aicorp.runtime import claude_code_builder, codex_builder

    for builder in (claude_code_builder, codex_builder):
        if builder.applies(services, agent, model):
            return builder
    return None


def _report_failure(services: Services, agent: AgentSpec, exc: Exception) -> None:
    try:
        services.store.send_memo(
            Memo(
                run_id=agent.run_id,
                kind="status",
                from_id=SYSTEM,
                to_id=agent.reports_to,
                subject=f"{agent.name} failed this turn",
                body=redact(
                    f"The runtime caught an error in {agent.name}'s turn: "
                    f"{type(exc).__name__}: {str(exc)[:300]}"
                ),
            )
        )
    except Exception:  # noqa: BLE001
        _log.exception("could not report failure of agent %s", agent.name)


def _commit(services: Services, run_id: str, agent: AgentSpec) -> None:
    try:
        _factory.workspace_for(services, run_id, agent.id).commit(f"{agent.name}: turn",
                                                                 author=agent.name)
    except Exception:  # noqa: BLE001 - a failed commit must not end the run
        _log.exception("workspace commit after %s's turn failed", agent.name)
    backup = getattr(services, "backup", None)
    if backup is not None:  # GitHub backup: throttled, in the background, never raises
        backup.on_commit(run_id)
