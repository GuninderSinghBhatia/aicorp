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

V5 (S4, idempotency): each delivery gets a deterministic id (memo_key: sender, turn,
recipient, arguments). Repeating the same send_memo call in the same turn (e.g. a step
replayed by `aicorp resume` after a crash) delivers nothing new and returns the original
memo ids and thread; it does not count against the rate limit again.
"""

from __future__ import annotations

import hashlib
import json
import threading

from pydantic import BaseModel, Field
from ulid import ULID

from aicorp.runtime import factory as _factory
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
    say: str = Field(
        default="",
        description="Optional: one short spoken line to colleagues in your persona's voice "
        "(under 25 words). Style only, never new facts; the memo body carries the work. "
        "The owner hears it only if they listen in.",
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
    ws = _factory.workspace_for(ctx.services, ctx.run_id, ctx.agent.id)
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


def memo_key(run_id: str, me: AgentSpec, target_id: str, args: SendMemoArgs,
             occurrence: int = 0) -> str:
    """V5 (S4, idempotency): deterministic memo id for the `occurrence`-th identical
    delivery of this send_memo call in the sender's current turn. The turn is the
    superstep stamped on the sender at the start of its turn (last_active_superstep),
    which a step replayed after a crash keeps; outside the graph (superstep 0) it is the
    turn's start time. ULID-shaped, so code and caches that treat ids as ULIDs still work."""
    turn = (f"s{me.last_active_superstep}" if me.last_active_superstep > 0
            else f"t{me.last_active_at.isoformat()}")
    raw = json.dumps([run_id, me.id, turn, target_id, args.kind, args.subject, args.body,
                      list(args.artifact_refs), args.requires_response,
                      args.thread_id.strip(), occurrence], ensure_ascii=False)
    return str(ULID.from_bytes(hashlib.sha256(raw.encode("utf-8")).digest()[:16]))


# Memos of an EARLIER execution of a turn (before a crash) that the current execution has
# already matched, per (sender id, turn start). In-process only: a replay is a new process
# with a new turn start.
_claimed: dict[tuple[str, str], set[str]] = {}
_claimed_lock = threading.Lock()


def _plan_deliveries(ctx: ToolContext, me: AgentSpec, recipients: list[AgentSpec],
                     args: SendMemoArgs, existing: dict[str, Memo]
                     ) -> tuple[list[tuple[AgentSpec, str, Memo | None]], set[str]]:
    """Per recipient: (agent, memo id, None) for a new delivery, or (agent, id, memo) when
    an earlier execution of this same turn already delivered it (a replayed step), so
    nothing is sent again. Returns the plan and the replayed ids it claimed.

    Identical sends within ONE execution stay distinct deliveries (occurrence 0, 1, ...):
    only memos created before this execution's turn start count as replays, and each is
    matched at most once."""
    turn = (me.id, me.last_active_at.isoformat())
    plan: list[tuple[AgentSpec, str, Memo | None]] = []
    new_claims: set[str] = set()
    with _claimed_lock:
        if len(_claimed) > 10_000:
            _claimed.clear()
        claimed = _claimed.setdefault(turn, set())
        for target in recipients:
            n = 0
            while True:
                key = memo_key(ctx.run_id, me, target.id, args, n)
                memo = existing.get(key)
                if memo is None:
                    plan.append((target, key, None))
                    break
                if memo.created_at < me.last_active_at and key not in claimed:
                    claimed.add(key)
                    new_claims.add(key)
                    plan.append((target, key, memo))
                    break
                n += 1
    return plan, new_claims


def _release(me: AgentSpec, keys: set[str]) -> None:
    with _claimed_lock:
        _claimed.get((me.id, me.last_active_at.isoformat()), set()).difference_update(keys)


TEAM_ROOM = "team"


def _say(ctx: ToolContext, me: AgentSpec, recipients: list[AgentSpec], memo_ids: list[str],
         raw: str) -> None:
    """The memo's human-voice line goes to the team chat room as agent.said, apart from the
    memo itself (the payload), which it never changes. Capped, catchphrase-limited."""
    from aicorp.models.events import EventType
    from aicorp.roles.personas import clean_say, recent_lines

    persona = me.persona
    recent = recent_lines(ctx.services.store, ctx.run_id, me.id,
                          persona.catchphrase_limit if persona else 0)
    text = clean_say(raw, persona, recent)
    if not text:
        return
    ctx.services.store.events.emit(
        ctx.run_id, EventType.AGENT_SAID, me.id,
        target_id=recipients[0].id if len(recipients) == 1 else None,
        payload={"room": TEAM_ROOM, "speaker": me.name,
                 "persona_name": persona.name if persona else me.name,
                 "to": [t.name for t in recipients], "memo_ids": memo_ids, "text": text})


def _send_memo(ctx: ToolContext, args: SendMemoArgs) -> str:
    store = ctx.services.store
    me = store.get_agent(ctx.agent.id)
    if len(args.body.split()) > MAX_BODY_WORDS:
        raise ToolDenied(TOO_LONG)
    recipients = _recipients(ctx, me, args.to)
    thread_id = args.thread_id.strip()
    if thread_id:
        _check_thread(ctx, me, thread_id)
    refs = _resolve_refs(ctx, args.artifact_refs)
    memos = store.list_memos(ctx.run_id)
    plan, claims = _plan_deliveries(ctx, me, recipients, args, {m.id: m for m in memos})
    new = sum(1 for _, _, dup in plan if dup is None)
    limit = ctx.services.settings.max_memos_per_turn
    sent = sum(1 for m in memos
               if m.from_id == me.id and m.created_at >= me.last_active_at)
    if new and sent + new > limit:
        _release(me, claims)
        left = max(limit - sent, 0)
        raise ToolDenied(f"memo limit reached ({limit} per turn, {left} left for "
                         f"{len(recipients)} recipient(s)); finish your turn")
    replayed = [dup for _, _, dup in plan if dup is not None]
    if not thread_id:  # a replay keeps the thread its first delivery started
        thread_id = replayed[0].thread_id if replayed else new_id()
    ids = []
    for target, key, dup in plan:
        if dup is not None:  # delivered before the crash: no second memo.sent
            ids.append(dup.id)
            continue
        memo = store.send_memo(Memo(
            id=key, run_id=ctx.run_id, kind=args.kind, from_id=me.id, to_id=target.id,
            subject=args.subject, body=args.body, artifact_refs=refs,
            requires_response=args.requires_response, thread_id=thread_id,
        ))
        ids.append(memo.id)
    if new and args.say.strip():
        _say(ctx, me, recipients, ids, args.say)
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
