"""Per-turn prompt construction (the prompt contract of Part C 2.5). S4 Roles implements.

Signature FROZEN (runtime's agent_turn calls it).
"""

from __future__ import annotations

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run

_MAX_FILES_LISTED = 200


def _name_of(agent_id: str, roster: list[AgentSpec]) -> str:
    for a in roster:
        if a.id == agent_id:
            return a.name
    return agent_id  # "owner", "system" or an unknown id


def build_turn_messages(
    agent: AgentSpec,
    run: Run,
    inbox: list[Memo],
    workspace_files: list[str],
    budget_remaining_usd: float,
    roster: list[AgentSpec],
) -> list[BaseMessage]:
    """System message: who you are, who you report to (by name), your budget, your tools,
    the approved spec + acceptance criteria (run.approved_proposal), the colleague roster
    (names and roles, to address memos), and the rules: "reference files by path or
    artifact id, keep memos under 200 words", "if blocked by missing spec details, send a
    spec_gap memo to the author of the spec", "when your task is done, send a status memo
    to whoever assigned it". Human message: the inbox memos (from-name, kind, subject,
    body, refs) and the workspace file list."""
    boss = "the owner" if agent.reports_to == "owner" else _name_of(agent.reports_to, roster)
    colleagues = [a for a in roster if a.id != agent.id and not a.protected and a.status != "retired"]
    ceo = next((a.name for a in roster if a.role == "ceo"), "the CEO")
    lines = [
        agent.system_prompt.strip(),
        "",
        f"You are {agent.name} (role: {agent.role}, team: {agent.team}). "
        f"You report to {boss}. Budget left: ${budget_remaining_usd:.4f}.",
        f"Your tools: {', '.join(agent.tools) or 'none'}.",
        "Colleagues (address memos by name): "
        + (", ".join(f"{a.name} ({a.role})" for a in colleagues) or "none"),
    ]
    p = run.approved_proposal
    if p is not None:
        lines += [
            "",
            f"Approved spec:\n{p.spec.strip()}",
            "Acceptance criteria:\n" + "\n".join(f"- {c}" for c in p.acceptance_criteria),
            f"Test command: {p.test_command}",
        ]
    else:
        lines += ["", f"Goal: {run.goal}"]
    lines += [
        "",
        "Rules:",
        "- Reference files by path or artifact id; keep memos under 200 words.",
        f"- If blocked by missing spec details, send a spec_gap memo to the author of the "
        f"spec ({ceo} for the approved spec).",
        "- When your task is done, send a status memo to whoever assigned it.",
        "- When you have nothing left to do this turn, reply with a short text and no tool call.",
    ]

    if inbox:
        memo_lines = []
        for m in inbox:
            refs = f"\n  refs: {', '.join(m.artifact_refs)}" if m.artifact_refs else ""
            memo_lines.append(
                f"- from {_name_of(m.from_id, roster)} [{m.kind}] {m.subject}\n  {m.body}{refs}"
            )
        inbox_text = "Inbox:\n" + "\n".join(memo_lines)
    else:
        inbox_text = "Inbox: (empty)"
    files = workspace_files[:_MAX_FILES_LISTED]
    more = len(workspace_files) - len(files)
    files_text = "Workspace files:\n" + ("\n".join(files) if files else "(empty)")
    if more > 0:
        files_text += f"\n... and {more} more"
    return [SystemMessage(content="\n".join(lines)), HumanMessage(content=f"{inbox_text}\n\n{files_text}")]
