"""Org tools: send_memo, declare_done. Part C 2.6.

send_memo addresses colleagues by NAME. Denied: unknown or retired names, yourself,
protected agents (the tester sits outside the chain of command), and more than
settings.max_memos_per_turn memos since the agent's last_active_at.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from aicorp.errors import ToolDenied
from aicorp.models.memos import Memo, MemoKind
from aicorp.tools.base import ToolContext, ToolSpec


class SendMemoArgs(BaseModel):
    to: str = Field(description="Recipient agent NAME, e.g. 'builder'.")
    kind: MemoKind
    subject: str
    body: str = Field(description="Under 200 words; reference files by path or artifact id.")
    artifact_refs: list[str] = Field(default_factory=list)
    requires_response: bool = False


class DeclareDoneArgs(BaseModel):
    summary: str = Field(description="What was delivered and where (paths).")


def _send_memo(ctx: ToolContext, args: SendMemoArgs) -> str:
    store = ctx.services.store
    me = store.get_agent(ctx.agent.id)
    target = store.get_agent_by_name(ctx.run_id, args.to)
    if target is None:
        names = [a.name for a in store.list_agents(ctx.run_id, status="active")
                 if not a.protected and a.id != me.id]
        raise ToolDenied(f"unknown recipient {args.to!r}; colleagues: {', '.join(names)}")
    if target.id == me.id:
        raise ToolDenied("you cannot send a memo to yourself")
    if target.protected:
        raise ToolDenied(f"{target.name} is protected and does not take memos from the team")
    if target.status == "retired":
        raise ToolDenied(f"{target.name} is retired")
    limit = ctx.services.settings.max_memos_per_turn
    sent = [m for m in store.list_memos(ctx.run_id)
            if m.from_id == me.id and m.created_at >= me.last_active_at]
    if len(sent) >= limit:
        raise ToolDenied(f"memo limit reached ({limit} per turn); finish your turn")
    memo = store.send_memo(Memo(
        run_id=ctx.run_id, kind=args.kind, from_id=me.id, to_id=target.id,
        subject=args.subject, body=args.body, artifact_refs=args.artifact_refs,
        requires_response=args.requires_response,
    ))
    return f"memo {memo.id} sent to {target.name}"


def _declare_done(ctx: ToolContext, args: DeclareDoneArgs) -> str:
    ctx.services.store.declare_done(ctx.run_id, actor_id=ctx.agent.id, summary=args.summary)
    return "done declared; the independent tester will now verify the deliverable"


SEND_MEMO = ToolSpec(
    name="send_memo",
    description="Send a short memo to a colleague by name.",
    args_model=SendMemoArgs,
    handler=_send_memo,
)
DECLARE_DONE = ToolSpec(
    name="declare_done",
    description="Declare the deliverable ready; the independent tester then verifies it.",
    args_model=DeclareDoneArgs,
    handler=_declare_done,
)
