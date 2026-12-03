"""Per-turn prompt construction (the prompt contract of Part C 2.5). S4 Roles implements;
V2 stream S3 Collaboration adds hiring rights, direct reports, memo kinds, team
addressing, thread replies and artifact references.

Signature FROZEN (runtime's agent_turn calls it).
"""

from __future__ import annotations

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from aicorp.bus.replay import TaskView
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run

_MAX_FILES_LISTED = 200

# When to use each memo kind (shown to every agent that has send_memo).
MEMO_KIND_GUIDE: tuple[tuple[str, str], ...] = (
    ("task", "assign work to someone (say what 'done' means)"),
    ("spec_gap", "the spec is missing a detail you need: ask the spec's author, set "
                 "requires_response=true, and wait for the answer before guessing"),
    ("question", "ask a colleague something that is not a spec gap"),
    ("answer", "reply to a question or spec_gap, in the same thread (pass its thread_id)"),
    ("review", "feedback on someone's work, pointing at the files you reviewed"),
    ("status", "report progress or completion to whoever assigned the work"),
    ("decision", "record a decision others must follow"),
)


def _name_of(agent_id: str, roster: list[AgentSpec]) -> str:
    for a in roster:
        if a.id == agent_id:
            return a.name
    return agent_id  # "owner", "system" or an unknown id


def _spec_author(agent: AgentSpec, roster: list[AgentSpec], ceo: str) -> str:
    """Who answers spec gaps: the planner (author of SPEC.md) if there is an active one
    other than you, else the CEO (owner of the approved spec)."""
    planner = next((a.name for a in roster if a.role == "planner" and a.status != "retired"
                    and a.id != agent.id), None)
    if planner:
        return f"{planner} (the planner, author of SPEC.md)"
    return f"{ceo} (owner of the approved spec)"


def _hiring_lines(agent: AgentSpec, run: Run, reports: list[AgentSpec],
                  budget_remaining_usd: float) -> list[str]:
    if not agent.can_hire or "hire" not in agent.tools:
        return ["Hiring: you cannot hire."]
    left = max(agent.max_children - len(reports), 0)
    lines = [
        f"Hiring: you may hire sub-agents with the hire tool: {len(reports)} of "
        f"{agent.max_children} direct reports used, {left} left. A hire's budget_usd is "
        f"carved from your remaining ${budget_remaining_usd:.4f} (you must keep a reserve), "
        "its tools must be a subset of yours, and task_subject/task_body become its first "
        "task memo. Hire only for a separable sub-task.",
    ]
    if run.hiring_frozen:
        lines.append("Hiring is FROZEN by HR (company spend is high): hire calls will be denied.")
    return lines


def build_turn_messages(
    agent: AgentSpec,
    run: Run,
    inbox: list[Memo],
    workspace_files: list[str],
    budget_remaining_usd: float,
    roster: list[AgentSpec],
    board: list[TaskView] | None = None,
) -> list[BaseMessage]:
    """System message: who you are, who you report to (by name), your budget, your tools,
    the approved spec + acceptance criteria (run.approved_proposal), the colleague roster
    (names and roles, to address memos), and the rules: "reference files by path or
    artifact id, keep memos under 200 words", "if blocked by missing spec details, send a
    spec_gap memo to the author of the spec", "when your task is done, send a status memo
    to whoever assigned it". Human message: the inbox memos (from-name, kind, subject,
    body, refs) and the workspace file list.

    V2: also your hiring rights (can_hire, direct reports used/max, remaining budget,
    freeze), your direct reports, the teams (for "team:<team>" addressing), the memo kinds
    and when to use each, and thread replies. Each inbox memo shows its memo id, thread id
    and whether a reply is requested.

    Task board (2026-12-03): `board` (bus.board.tasks) is shown after the inbox (it holds
    agent-written titles and notes, so it stays out of the system message), with a rule
    to keep one's own tasks current when the agent has update_task."""
    boss = "the owner" if agent.reports_to == "owner" else _name_of(agent.reports_to, roster)
    colleagues = [a for a in roster if a.id != agent.id and not a.protected and a.status != "retired"]
    reports = [a for a in roster if a.parent_id == agent.id and a.status != "retired"]
    ceo = next((a.name for a in roster if a.role == "ceo"), "the CEO")
    teams: dict[str, list[str]] = {}
    for a in roster:
        if not a.protected and a.status != "retired":
            teams.setdefault(a.team, []).append(a.name)
    lines = [
        agent.system_prompt.strip(),
        "",
        f"You are {agent.name} (role: {agent.role}, team: {agent.team}). "
        f"You report to {boss}. Budget left: ${budget_remaining_usd:.4f}.",
        f"Your tools: {', '.join(agent.tools) or 'none'}.",
        "Colleagues (address memos by name): "
        + (", ".join(f"{a.name} ({a.role})" for a in colleagues) or "none"),
        "Your direct reports: "
        + (", ".join(f"{a.name} ({a.role}, {a.status})" for a in reports) or "none"),
        "Teams (address a whole team with to=\"team:<team>\"): "
        + ("; ".join(f"{t}: {', '.join(names)}" for t, names in teams.items()) or "none"),
        *_hiring_lines(agent, run, reports, budget_remaining_usd),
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
        "- Reference files by path or artifact id; keep memos under 200 words. Put long "
        "content in a workspace file and list it in artifact_refs (write_file returns the "
        "artifact id; a path is resolved to its latest artifact id; read_file accepts both).",
        f"- If blocked by missing spec details, send a spec_gap memo to the author of the "
        f"spec: {_spec_author(agent, roster, ceo)}.",
        "- When your task is done, send a status memo to whoever assigned it.",
        "- When you have nothing left to do this turn, reply with a short text and no tool call.",
        *([
            "- The task board is the shared truth of who does what. Assigning work = a memo "
            "of kind 'task' (it becomes a task owned by the recipient). Keep your own tasks "
            "current with update_task: done when finished, blocked (with a note) when stuck."
        ] if "update_task" in agent.tools else []),
        "",
        "Memo kinds (send_memo kind=...):",
        *(f"- {kind}: {use}" for kind, use in MEMO_KIND_GUIDE),
        "Threads: to reply inside a conversation pass the memo's thread_id from your inbox; "
        "leave thread_id empty to start a new thread. Answer every memo marked 'reply "
        "requested' in its thread.",
    ]

    # V5: memo bodies that look like an injection, and agent-chosen file names, are
    # shown as data (security.untrusted).
    from aicorp.security.untrusted import UNTRUSTED_RULE, render_memo_body, safe_file_name

    if inbox:
        memo_lines = []
        for m in inbox:
            refs = f"\n  refs: {', '.join(m.artifact_refs)}" if m.artifact_refs else ""
            reply = " | reply requested" if m.requires_response else ""
            memo_lines.append(
                f"- from {_name_of(m.from_id, roster)} [{m.kind}] {m.subject}\n"
                f"  {render_memo_body(m.id, m.body)}{refs}"
                f"\n  memo: {m.id} | thread: {m.thread_id}{reply}"
            )
        inbox_text = "Inbox:\n" + "\n".join(memo_lines)
    else:
        inbox_text = "Inbox: (empty)"
    files = [safe_file_name(f) for f in workspace_files[:_MAX_FILES_LISTED]]
    more = len(workspace_files) - len(files)
    files_text = "Workspace files:\n" + ("\n".join(files) if files else "(empty)")
    if more > 0:
        files_text += f"\n... and {more} more"
    if UNTRUSTED_RULE:
        lines.append(UNTRUSTED_RULE)
    board_text = ""
    if board is not None:
        from aicorp.bus.board import prompt_lines

        board_text = "\n".join(prompt_lines(board, agent, roster)).strip() + "\n\n"
    return [SystemMessage(content="\n".join(lines)),
            HumanMessage(content=f"{inbox_text}\n\n{board_text}{files_text}")]
