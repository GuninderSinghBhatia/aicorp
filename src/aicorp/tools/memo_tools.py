"""Memo tool: send_memo. Part C 2.6. V2 stream S3 Collaboration owns this file.

Typed peer-to-peer memos (kinds: task, spec_gap, review, status, question, answer,
decision). Routing rules:

- `to` is a colleague's NAME, or "team:<team>" for a fan-out: one memo per ACTIVE,
  non-protected member of that team except the sender (idle members are skipped; HR
  reactivates an idle agent when a memo is addressed to it by name).
- Denied (ToolDenied -> tool.denied): unknown or retired names, yourself, protected
  agents (tester, HR sit outside the chain of command), a team with nobody to reach,
  bodies over MAX_BODY_WORDS words, unknown artifact refs, unknown threads, and the rate
  limit.
- Rate limit: at most settings.max_memos_per_turn DELIVERED memos per turn, counted since
  the agent's last_active_at (touched at the start of each turn). A team fan-out counts
  one per recipient and is refused as a whole if it would go over the limit.
- thread_id: empty -> a new thread (one thread shared by every copy of a fan-out). Given
  -> must be a thread of this run that the sender already takes part in (sent or
  received a memo in it); the memo joins that thread.
- artifact_refs: each ref is an artifact id of this run, or a workspace path. A path is
  resolved to the LATEST artifact id recorded for it; a path that exists in the workspace
  but was never recorded as an artifact (e.g. created by run_shell) is kept as the
  normalised path. Anything else is denied.

Every delivered memo goes through store.send_memo, which emits memo.sent.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from aicorp.errors import ToolDenied
from aicorp.models.memos import Memo, MemoKind
from aicorp.models.org import AgentSpec, new_id
from aicorp.tools.base import ToolContext, ToolSpec

TEAM_PREFIX = "team:"
# The prompt asks for under 200 words; bodies are refused only past this hard ceiling.
MAX_BODY_WORDS = 250
TOO_LONG = "keep memos under 200 words; put long content in a file"


class SendMemoArgs(BaseModel):
    to: str = Field(
        description="Recipient agent NAME, e.g. 'builder', or 'team:<team>' to reach every "
        "active member of a team."
    )
    kind: MemoKind
    subject: str
    body: str = Field(description="Under 200 words; reference files by path or artifact id.")
    artifact_refs: list[str] = Field(
        default_factory=list,
        description="Artifact ids (returned by write_file) or workspace paths.",
    )
    requires_response: bool = False
    thread_id: str = Field(
        default="",
        description="Reply inside an existing thread (the thread id shown in your inbox). "
        "Empty starts a new thread.",
    )


def _recipients(ctx: ToolContext, me: AgentSpec, to: str) -> list[AgentSpec]:
    store = ctx.services.store
    to = to.strip()
    if to.startswith(TEAM_PREFIX):
        team = to[len(TEAM_PREFIX):].strip()
        members = [a for a in store.list_agents(ctx.run_id, status="active")
                   if a.team == team and not a.protected and a.id != me.id]
        if not members:
            teams = sorted({a.team for a in store.list_agents(ctx.run_id, status="active")
                            if not a.protected})
            raise ToolDenied(f"team {team!r} has no active members besides you; "
                             f"teams: {', '.join(teams)}")
        return members
    target = store.get_agent_by_name(ctx.run_id, to)
    if target is None:
        names = [a.name for a in store.list_agents(ctx.run_id, status="active")
                 if not a.protected and a.id != me.id]
        raise ToolDenied(f"unknown recipient {to!r}; colleagues: {', '.join(names)}")
    if target.id == me.id:
        raise ToolDenied("you cannot send a memo to yourself")
    if target.protected:
        raise ToolDenied(f"{target.name} is protected and does not take memos from the team")
    if target.status == "retired":
        raise ToolDenied(f"{target.name} is retired")
    return [target]


def _resolve_refs(ctx: ToolContext, refs: list[str]) -> list[str]:
    if not refs:
        return []
    artifacts = ctx.services.store.list_artifacts(ctx.run_id)  # creation order
    by_id = {a.id: a for a in artifacts}
    latest_by_path = {a.path: a.id for a in artifacts}  # later rows overwrite earlier ones
    ws = ctx.services.workspaces.get(ctx.run_id)
    out: list[str] = []
    for raw in refs:
        ref = raw.strip()
        if ref in by_id:
            resolved = ref
        else:
            try:
                rel = ws.relpath(ref)
            except ToolDenied:
                raise ToolDenied(f"unknown artifact ref {raw!r}") from None
            if rel in latest_by_path:
                resolved = latest_by_path[rel]
            elif ws.resolve(rel).is_file():
                resolved = rel
            else:
                raise ToolDenied(
                    f"unknown artifact ref {raw!r}: use an artifact id from write_file or "
                    "the path of an existing workspace file"
                )
        if resolved not in out:
            out.append(resolved)
    return out


def _check_thread(ctx: ToolContext, me: AgentSpec, thread_id: str) -> None:
    in_thread = [m for m in ctx.services.store.list_memos(ctx.run_id) if m.thread_id == thread_id]
    if not in_thread:
        raise ToolDenied(f"unknown thread {thread_id!r}; leave thread_id empty to start one")
    if not any(me.id in (m.from_id, m.to_id) for m in in_thread):
        raise ToolDenied(f"you are not part of thread {thread_id!r}")


def _send_memo(ctx: ToolContext, args: SendMemoArgs) -> str:
    store = ctx.services.store
    me = store.get_agent(ctx.agent.id)
    if len(args.body.split()) > MAX_BODY_WORDS:
        raise ToolDenied(TOO_LONG)
    recipients = _recipients(ctx, me, args.to)
    limit = ctx.services.settings.max_memos_per_turn
    sent = sum(1 for m in store.list_memos(ctx.run_id)
               if m.from_id == me.id and m.created_at >= me.last_active_at)
    if sent + len(recipients) > limit:
        left = max(limit - sent, 0)
        raise ToolDenied(f"memo limit reached ({limit} per turn, {left} left for "
                         f"{len(recipients)} recipient(s)); finish your turn")
    thread_id = args.thread_id.strip()
    if thread_id:
        _check_thread(ctx, me, thread_id)
    else:
        thread_id = new_id()
    refs = _resolve_refs(ctx, args.artifact_refs)
    ids = []
    for target in recipients:
        memo = store.send_memo(Memo(
            run_id=ctx.run_id, kind=args.kind, from_id=me.id, to_id=target.id,
            subject=args.subject, body=args.body, artifact_refs=refs,
            requires_response=args.requires_response, thread_id=thread_id,
        ))
        ids.append(memo.id)
    names = ", ".join(t.name for t in recipients)
    refs_txt = f"; refs: {', '.join(refs)}" if refs else ""
    if len(ids) == 1:
        return f"memo {ids[0]} sent to {names} (thread {thread_id}){refs_txt}"
    return f"{len(ids)} memos sent to {names} (thread {thread_id}){refs_txt}"


SEND_MEMO = ToolSpec(
    name="send_memo",
    description=(
        "Send a short typed memo to a colleague by name, or to every active member of a "
        "team with to='team:<team>'. Pass thread_id to reply inside an existing thread."
    ),
    args_model=SendMemoArgs,
    handler=_send_memo,
)
