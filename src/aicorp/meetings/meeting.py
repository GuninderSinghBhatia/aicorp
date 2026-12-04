"""Meeting mechanics. V3 stream S1 Meetings implements. Part C 2.10.

Signatures FROZEN: runtime/graph.py's meeting_node calls these. The node runs ONE round
per graph execution and calls interrupt() once for the human seat, so every function here
must be idempotent: the node re-runs from the top when the owner answers.

LLM calls for meeting speech use a side identity (agent copy with name/role
"<name>@meeting") through runtime.llm.governed_call: budget and gate still apply to the
real agent id, but scripted fake LLMs keep their main scripts untouched.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from aicorp.models.meeting import MeetingInfo

if TYPE_CHECKING:
    from aicorp.services import Services


def due_trigger(services: Services, run_id: str) -> str | None:
    """The milestone trigger that should start a meeting now, or None. Each trigger in
    settings.meeting_triggers fires at most once per run:
    - "after_planning": org approved and no meeting held yet for it.
    - "first_build": a team agent's run_tests reported tests_ok=yes for the first time.
    - "before_delivery": the CEO declared done and the tester has not run yet."""
    enabled = set(services.settings.meeting_triggers)
    held = {e.payload.get("trigger")
            for e in _events(services, run_id, EventType.MEETING_STARTED)}
    for trigger in MEETING_TRIGGERS:  # milestone order
        if trigger in enabled and trigger not in held and _CHECKS[trigger](services, run_id):
            return trigger
    return None


def open_meeting(services: Services, run_id: str, trigger: str) -> MeetingInfo:
    """Idempotent: return the open meeting for `trigger` if meeting.started exists without a
    meeting.decision; else emit meeting.started (actor CEO, payload: trigger, agenda,
    participant ids/names, max_rounds) and return it. Participants: CEO first, then the
    active non-protected agents at depth 1 (team leads); never tester or HR."""
    decided = {e.payload.get("meeting_id")
               for e in _events(services, run_id, EventType.MEETING_DECISION)}
    for evt in reversed(_events(services, run_id, EventType.MEETING_STARTED)):
        if evt.payload.get("trigger") == trigger and evt.id not in decided:
            return _info(run_id, evt)
    store = services.store
    agents = store.list_agents(run_id)
    ceo = next((a for a in agents if a.role == "ceo"), None)
    participants = ([ceo] if ceo is not None else []) + [
        a for a in agents
        if a.depth == 1 and a.status == "active" and not a.protected
        and a.role not in _NEVER_PARTICIPATE and (ceo is None or a.id != ceo.id)
    ]
    evt = store.events.emit(
        run_id, EventType.MEETING_STARTED, ceo.id if ceo is not None else SYSTEM,
        payload={
            "trigger": trigger,
            "agenda": AGENDAS.get(trigger, trigger),
            "participant_ids": [a.id for a in participants],
            "participant_names": [a.name for a in participants],
            "max_rounds": max(1, int(services.settings.meeting_max_rounds)),
        },
    )
    return _info(run_id, evt)


def run_round(services: Services, run_id: str, meeting_id: str, round_no: int) -> None:
    """Idempotent: each participant who has not yet spoken in this round speaks once
    (round-robin, in order), seeing the agenda and the transcript so far. Emits
    meeting.message (actor agent, payload: meeting_id, round, text)."""
    store = services.store
    info = _info(run_id, _started(services, run_id, meeting_id))
    goal = store.get_run(run_id).goal
    for agent_id in info.participant_ids:
        spoken = {(e.actor_id, e.payload.get("round"))
                  for e in _messages(services, run_id, meeting_id)}
        if (agent_id, round_no) in spoken:
            continue
        agent = store.get_agent(agent_id)
        side = agent.model_copy(update={"name": f"{agent.name}@meeting",
                                        "role": f"{agent.role}@meeting"})
        persona = agent.persona
        style, recent = "", []
        if persona is not None:
            recent = recent_lines(store, run_id, agent.id, persona.catchphrase_limit)
            style = "\n\n" + style_block(
                persona, catchphrase_ok=catchphrase_allowed(persona, recent), for_meeting=True)
        messages = [
            SystemMessage(content=(
                f"You are {agent.name}, the {agent.role} of this company, in a short strategy "
                f"meeting (round {round_no} of {info.max_rounds}). Company goal: {goal}\n"
                f"Agenda: {info.agenda}\n"
                "Speak once: 2-4 sentences, concrete (what to do, who does it, what to cut). "
                "Plain text only; no tools. Lines from the OWNER are the client's input."
                + style
            )),
            HumanMessage(content=(
                "Transcript so far:\n" + _transcript_text(services, run_id, meeting_id)
                + f"\n\nYour turn, {agent.name}."
            )),
        ]
        try:
            resp = governed_call(services, side, messages, [])
            said = _clean(resp.message.content) or "(nothing to add)"
        except TurnAborted as exc:  # only this speaker is out; Halted propagates
            said = ("(no budget to speak)" if exc.reason == "agent_budget_exceeded"
                    else f"(cannot speak: {exc.reason})")
        if persona is not None and not catchphrase_allowed(persona, recent):
            said = _clean(drop_catchphrases(said, persona)) or said
        store.events.emit(
            run_id, EventType.MEETING_MESSAGE, agent_id,
            payload={"meeting_id": meeting_id, "round": round_no, "text": said,
                     "speaker": agent.name,
                     **({"persona_name": persona.name} if persona is not None else {})},
        )


def human_seat_prompt(services: Services, run_id: str, meeting_id: str,
                      round_no: int) -> dict[str, Any]:
    """Idempotent: emit human.interrupt (kind "meeting", meeting_id, round) once and return
    the interrupt payload: {"kind": "meeting", "meeting_id", "trigger", "round",
    "max_rounds", "agenda", "transcript": [{"speaker", "round", "text"}]}."""
    info = _info(run_id, _started(services, run_id, meeting_id))
    if not _seat_event(services, run_id, EventType.HUMAN_INTERRUPT, meeting_id, round_no):
        services.store.events.emit(
            run_id, EventType.HUMAN_INTERRUPT, SYSTEM, target_id=OWNER,
            payload={"kind": "meeting", "meeting_id": meeting_id, "round": round_no,
                     "trigger": info.trigger},
        )
    return {
        "kind": "meeting",
        "meeting_id": meeting_id,
        "trigger": info.trigger,
        "round": round_no,
        "max_rounds": info.max_rounds,
        "agenda": info.agenda,
        "transcript": transcript(services, run_id, meeting_id),
    }


def record_human(services: Services, run_id: str, meeting_id: str, round_no: int,
                 answer: Any) -> None:
    """answer is {"say": text} or {"skip": true} (anything else = skip). Emits human.reply
    and, when the owner spoke, meeting.message (actor "owner")."""
    if _seat_event(services, run_id, EventType.HUMAN_REPLY, meeting_id, round_no):
        return  # already recorded
    said = ""
    if (isinstance(answer, dict) and not answer.get("skip")
            and isinstance(answer.get("say"), str)):
        said = _clean(answer["say"], limit=_OWNER_LIMIT)
    store = services.store
    store.events.emit(
        run_id, EventType.HUMAN_REPLY, OWNER,
        payload={"kind": "meeting", "meeting_id": meeting_id, "round": round_no,
                 "skipped": not said, "say": said},
    )
    if said:
        store.events.emit(
            run_id, EventType.MEETING_MESSAGE, OWNER,
            payload={"meeting_id": meeting_id, "round": round_no, "text": said,
                     "speaker": OWNER},
        )


def close_meeting(services: Services, run_id: str, meeting_id: str) -> str:
    """Idempotent: the CEO writes the decision from the transcript (owner input weighs in);
    emit meeting.decision (payload: meeting_id, trigger, decision) and send a "decision"
    memo to the CEO from "system". Returns the decision text."""
    store = services.store
    info = _info(run_id, _started(services, run_id, meeting_id))
    existing = next((e for e in _events(services, run_id, EventType.MEETING_DECISION)
                     if e.payload.get("meeting_id") == meeting_id), None)
    owner_input = [line["text"] for line in transcript(services, run_id, meeting_id)
                   if line["speaker"] == OWNER]
    ceo = next((a for a in store.list_agents(run_id) if a.role == "ceo"), None)
    if existing is not None:
        decision = str(existing.payload.get("decision", ""))
    else:
        decision = _decide(services, run_id, info, ceo)
        store.events.emit(
            run_id, EventType.MEETING_DECISION, ceo.id if ceo is not None else SYSTEM,
            payload={"meeting_id": meeting_id, "trigger": info.trigger, "decision": decision,
                     "owner_input": owner_input},
        )
    # The memo's thread_id is the meeting id, so a re-run never sends it twice.
    if ceo is not None and not any(m.kind == "decision" and m.thread_id == meeting_id
                                   for m in store.list_memos(run_id)):
        body = f"Agenda: {info.agenda}\n\nDecision:\n{decision}"
        if owner_input:
            body += "\n\nThe owner (client) said:\n" + "\n".join(f"- {t}" for t in owner_input)
        store.send_memo(Memo(
            run_id=run_id, kind="decision", from_id=SYSTEM, to_id=ceo.id,
            subject=f"Meeting decision ({info.trigger})", body=body, thread_id=meeting_id,
        ))
    return decision


# ============================================================================
# Helpers (not part of the frozen contract).
# ============================================================================

from langchain_core.messages import HumanMessage, SystemMessage

from aicorp.errors import NotFound, TurnAborted
from aicorp.models.events import Event, EventType
from aicorp.models.meeting import MEETING_TRIGGERS
from aicorp.models.memos import Memo
from aicorp.models.org import OWNER, SYSTEM, AgentSpec
from aicorp.redact import redact
from aicorp.roles.personas import (
    catchphrase_allowed,
    drop_catchphrases,
    recent_lines,
    style_block,
)
from aicorp.runtime.llm import content_text, governed_call

AGENDAS: dict[str, str] = {
    "after_planning": "Kickoff: confirm plan, risks, who does what",
    "first_build": "First working build: what is left, what to cut",
    "before_delivery": "Before delivery: is it ready, anything to fix first",
}
_NEVER_PARTICIPATE = ("tester", "hr")
_SPEECH_LIMIT = 1200
_OWNER_LIMIT = 2000
_DECISION_LIMIT = 1500
NO_DECISION = "(The CEO could not write a decision; continue with the approved plan.)"


def _events(services: Services, run_id: str, type: EventType) -> list[Event]:
    return services.store.events.query(run_id, types=[type])


def _started(services: Services, run_id: str, meeting_id: str) -> Event:
    for evt in _events(services, run_id, EventType.MEETING_STARTED):
        if evt.id == meeting_id:
            return evt
    raise NotFound(f"meeting {meeting_id} in run {run_id}")


def _info(run_id: str, evt: Event) -> MeetingInfo:
    p = evt.payload
    return MeetingInfo(id=evt.id, run_id=run_id, trigger=str(p.get("trigger", "")),
                       agenda=str(p.get("agenda", "")),
                       participant_ids=list(p.get("participant_ids") or []),
                       max_rounds=int(p.get("max_rounds", 2)))


def _seat_event(services: Services, run_id: str, type: EventType, meeting_id: str,
                round_no: int) -> bool:
    return any(e.payload.get("kind") == "meeting" and e.payload.get("meeting_id") == meeting_id
               and e.payload.get("round") == round_no
               for e in _events(services, run_id, type))


def _messages(services: Services, run_id: str, meeting_id: str) -> list[Event]:
    return [e for e in _events(services, run_id, EventType.MEETING_MESSAGE)
            if e.payload.get("meeting_id") == meeting_id]


def transcript(services: Services, run_id: str, meeting_id: str) -> list[dict[str, Any]]:
    """[{"speaker", "round", "text"}] in speaking order (owner lines have speaker "owner")."""
    return [{"speaker": str(e.payload.get("speaker") or e.actor_id),
             "round": e.payload.get("round"), "text": str(e.payload.get("text", ""))}
            for e in _messages(services, run_id, meeting_id)]


def _transcript_text(services: Services, run_id: str, meeting_id: str) -> str:
    lines = []
    for line in transcript(services, run_id, meeting_id):
        who = "OWNER (the client)" if line["speaker"] == OWNER else line["speaker"]
        lines.append(f"[round {line['round']}] {who}: {line['text']}")
    return "\n".join(lines) or "(nobody has spoken yet)"


def _clean(content: Any, limit: int = _SPEECH_LIMIT) -> str:
    text = redact(content_text(content).strip())
    return text if len(text) <= limit else text[:limit] + "..."


def _decide(services: Services, run_id: str, info: MeetingInfo,
            ceo: AgentSpec | None) -> str:
    """One governed_call as "ceo@meeting". TurnAborted -> a fallback decision (the meeting
    still closes); Halted propagates."""
    if ceo is None:
        return NO_DECISION
    side = ceo.model_copy(update={"name": f"{ceo.name}@meeting", "role": f"{ceo.role}@meeting"})
    goal = services.store.get_run(run_id).goal
    messages = [
        SystemMessage(content=(
            f"You are the CEO closing a short strategy meeting. Company goal: {goal}\n"
            f"Agenda: {info.agenda}\n"
            "Write the decision in under 150 words: what the team does next, who does it, "
            "and what is cut. Lines marked OWNER are the client's input: follow them unless "
            "they are impossible, and say so if so. Plain text only; no tools."
        )),
        HumanMessage(content="Transcript:\n" + _transcript_text(services, run_id, info.id)),
    ]
    try:
        resp = governed_call(services, side, messages, [])
    except TurnAborted:
        return NO_DECISION
    return _clean(resp.message.content, limit=_DECISION_LIMIT) or NO_DECISION


def _after_planning(services: Services, run_id: str) -> bool:
    return bool(_events(services, run_id, EventType.ORG_APPROVED))


def _first_build(services: Services, run_id: str) -> bool:
    roles = {a.id: a.role for a in services.store.list_agents(run_id)}
    return any(
        e.payload.get("tool") == "run_tests" and roles.get(e.actor_id, "tester") != "tester"
        and _tests_ok(e.payload)
        for e in _events(services, run_id, EventType.TOOL_CALL)
    )


def _tests_ok(payload: dict) -> bool:
    """The registry's parsed `tests_ok` field when present (it reads the full output);
    the output preview only for events logged before that field existed."""
    if "tests_ok" in payload:
        return payload.get("tests_ok") is True
    return "tests_ok=yes" in str(payload.get("output", ""))


def _before_delivery(services: Services, run_id: str) -> bool:
    if not services.store.get_run(run_id).done_declared:
        return False
    declared = _events(services, run_id, EventType.RUN_DONE_DECLARED)
    after = (declared[-1].seq or 0) if declared else 0
    return not services.store.events.query(run_id, types=[EventType.TEST_STARTED],
                                           after_seq=after)


_CHECKS = {
    "after_planning": _after_planning,
    "first_build": _first_build,
    "before_delivery": _before_delivery,
}
