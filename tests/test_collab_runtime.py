"""S3 Collaboration (V2): turn prompts (hiring rights, reports, memo kinds, teams, threads),
dispatcher fan-out over active agents, and agent_turn seeing budget changes mid-turn."""

from __future__ import annotations

from collections.abc import Sequence

from langchain_core.messages import AIMessage, BaseMessage
from langgraph.types import Send

from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec
from aicorp.roles.prompts import build_turn_messages
from aicorp.runtime.agent_turn import run_agent_turn
from aicorp.runtime.dispatcher import dispatch
from aicorp.runtime.fake_llm import text, tool_call
from aicorp.tools.base import ROLE_TOOLS
from tests.test_collab_memos import Org, org  # noqa: F401 - `org` is a fixture


def _prompt(org: Org, name: str, inbox: list[Memo] | None = None,
            budget: float = 0.1) -> tuple[str, str]:
    run = org.store.get_run(org.run.id)
    msgs = build_turn_messages(org.agent(name), run, inbox or [], ["SPEC.md"], budget,
                               org.store.list_agents(org.run.id))
    return str(msgs[0].content), str(msgs[1].content)


def _hiring_builder(org: Org) -> AgentSpec:
    b = org.agent("builder")
    org.store.agents[b.id] = b.model_copy(update={
        "can_hire": True, "max_children": 2, "tools": ROLE_TOOLS["builder"]})
    org.add("intern1", "intern", "engineering", parent="builder")
    return org.agent("builder")


# ---- prompts --------------------------------------------------------------------------


def test_prompt_shows_hiring_rights_and_reports(org: Org) -> None:
    _hiring_builder(org)
    sys_txt, _ = _prompt(org, "builder", budget=0.1234)
    assert "1 of 2 direct reports used, 1 left" in sys_txt
    assert "$0.1234" in sys_txt and "subset of yours" in sys_txt
    assert "Your direct reports: intern1 (intern, active)" in sys_txt
    assert "FROZEN" not in sys_txt
    org.store.set_hiring_frozen(org.run.id, True, actor_id="hr", reason="80%")
    sys_txt, _ = _prompt(org, "builder")
    assert "Hiring is FROZEN" in sys_txt


def test_prompt_for_agent_without_hiring_rights(org: Org) -> None:
    sys_txt, _ = _prompt(org, "fixer")
    assert "Hiring: you cannot hire." in sys_txt
    assert "Your direct reports: none" in sys_txt


def test_prompt_lists_ceo_reports_and_teams(org: Org) -> None:
    sys_txt, _ = _prompt(org, "ceo")
    reports_line = next(l for l in sys_txt.splitlines() if l.startswith("Your direct reports"))
    assert "planner (planner, active)" in reports_line and "idle_dev (intern, idle)" in reports_line
    assert "old_dev" not in reports_line  # retired
    teams_line = next(l for l in sys_txt.splitlines() if l.startswith("Teams"))
    assert 'to="team:<team>"' in teams_line
    assert "engineering: planner, builder, fixer, idle_dev" in teams_line and "qa: qa1" in teams_line
    assert "tester" not in teams_line and "hr:" not in teams_line


def test_prompt_explains_memo_kinds_threads_and_artifacts(org: Org) -> None:
    sys_txt, _ = _prompt(org, "builder")
    for kind in ("task", "spec_gap", "question", "answer", "review", "status", "decision"):
        assert f"- {kind}: " in sys_txt
    assert "requires_response=true" in sys_txt
    assert "thread_id" in sys_txt and "reply requested" in sys_txt
    assert "artifact id" in sys_txt and "200 words" in sys_txt
    # spec gaps go to the planner (author of SPEC.md); the planner itself asks the CEO
    assert "spec_gap memo to the author of the spec: planner" in sys_txt
    planner_txt, _ = _prompt(org, "planner")
    assert "spec_gap memo to the author of the spec: ceo" in planner_txt


def test_inbox_shows_memo_and_thread_ids(org: Org) -> None:
    b, p = org.agent("builder"), org.agent("planner")
    memo = Memo(run_id=org.run.id, kind="spec_gap", from_id=b.id, to_id=p.id,
                subject="Duplicates?", body="What happens on duplicate URLs?",
                artifact_refs=["01ART"], requires_response=True)
    _, human = _prompt(org, "planner", [memo])
    assert "- from builder [spec_gap] Duplicates?" in human
    assert f"memo: {memo.id} | thread: {memo.thread_id} | reply requested" in human
    assert "refs: 01ART" in human


# ---- dispatcher -----------------------------------------------------------------------


def _send(org: Org, to: str) -> None:
    org.store.send_memo(Memo(run_id=org.run.id, kind="task", from_id="owner",
                             to_id=org.agent(to).id, subject="s", body="b"))


def _dispatched(org: Org) -> list[str]:
    cmd = dispatch(org.services, {"run_id": org.run.id, "superstep": 0, "idle_nudges": 0})
    return [org.store.get_agent(s.arg["agent_id"]).name for s in cmd.goto if isinstance(s, Send)]


def test_dispatcher_fans_out_active_agents_only(org: Org) -> None:
    for name in ("builder", "fixer", "idle_dev", "old_dev", "tester", "hr"):
        _send(org, name)
    # a freshly hired agent with its first task memo is dispatched like anyone else
    org.add("intern1", "intern", "engineering", parent="builder")
    _send(org, "intern1")
    assert _dispatched(org) == ["builder", "fixer", "intern1"]


def test_dispatcher_runs_an_agent_once_reactivated(org: Org) -> None:
    _send(org, "idle_dev")
    assert _dispatched(org) == ["ceo"]  # nobody else ready: the CEO gets a nudge
    org.store.set_agent_status(org.agent("idle_dev").id, "active", actor_id="hr")  # HR
    assert "idle_dev" in _dispatched(org)


# ---- agent_turn -----------------------------------------------------------------------


def test_agent_turn_sees_budget_carved_mid_turn(org: Org) -> None:
    """A hire carves budget out of the caller during its turn; later LLM calls in the same
    turn must be governed with the new allocation."""
    builder = org.agent("builder")
    seen: list[float] = []

    def carve(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
        seen.append(agent.budget_usd)
        org.store.set_agent_budget(agent.id, 0.07, actor_id=agent.id, reason="hire carve-out")
        return tool_call("list_files", {})

    def after(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
        seen.append(agent.budget_usd)
        return text("done")

    org.services.llm.add("builder", carve, after)  # type: ignore[attr-defined]
    _send(org, "builder")
    run_agent_turn(org.services, org.run.id, builder.id, 1)
    assert seen == [0.1, 0.07]
