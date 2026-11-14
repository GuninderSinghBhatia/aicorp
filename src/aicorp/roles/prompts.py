"""Per-turn prompt construction (the prompt contract of Part C 2.5). S4 Roles implements.

Signature FROZEN (runtime's agent_turn calls it).
"""

from __future__ import annotations

from langchain_core.messages import BaseMessage

from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run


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
    raise NotImplementedError("S4")
