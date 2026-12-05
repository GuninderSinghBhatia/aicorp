"""Personas: hiring-time voices for agents, and the rules that keep them style only.
See docs/agent-voice-and-meetings.md.

Who does what:
- The CEO may write a persona for each seat in its org proposal (RoleProposal.persona) and
  for a hire (HireRequest.persona), in the same call that does the work: no extra model
  call.
- HR (`staff`) stores it with the agent. It fills in a persona that is missing, replaces
  one that is a near-duplicate of a colleague's (same name, or nearly the same voice and
  habits), gives a sub-agent a toned-down copy of its parent's style with its own name and
  one quirk, and gives everyone a distinct read-aloud voice. All of this is deterministic
  (seeded by run and agent name), so a replayed or resumed run hires the same people.

Persona text only ever reaches two prompts: the style block of the agent's turn (for the
optional `say` line of send_memo) and its meeting speech. `clean_say` caps a `say` line
and enforces the catchphrase limit.
"""

from __future__ import annotations

import difflib
import hashlib
import re
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING

from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM
from aicorp.models.persona import PITCH_RANGE, RATE_RANGE, Persona

if TYPE_CHECKING:
    from aicorp.bus.contracts import Store
    from aicorp.models.org import AgentSpec

# ---- the pool HR draws from (original, generic; no real people) ---------------------------

NAMES: tuple[str, ...] = (
    "Maya", "Theo", "Priya", "Jonah", "Ines", "Kofi", "Lena", "Arjun", "Noor", "Felix",
    "Sana", "Mateo", "Hana", "Ravi", "Elsa", "Omar", "Tara", "Luca", "Wren", "Diego",
    "Yuki", "Bea", "Ezra", "Mira", "Cal", "Asha", "Niko", "Rosa", "Idris", "June",
)

VOICES: tuple[str, ...] = (
    "calm, dry humor, thinks out loud",
    "upbeat, quick, likes lists",
    "warm, patient, explains with examples",
    "blunt, practical, few words",
    "curious, asks one good question",
    "steady, careful, double-checks",
    "playful, light, keeps things moving",
    "thoughtful, measured, a bit formal",
    "energetic, decisive, likes a plan",
    "laid-back, friendly, low drama",
    "precise, quiet, a little wry",
    "encouraging, positive, gives credit",
)

QUIRKS: tuple[str, ...] = (
    "says 'okay so' before a plan",
    "hates vague specs",
    "names the risk first",
    "says 'quick one' before a question",
    "sums up in one line at the end",
    "likes a checklist",
    "says 'good catch' when someone finds a bug",
    "counts things out: one, two, three",
    "says 'small thing' before a nitpick",
    "asks 'what does done look like?'",
    "says 'on it' when taking work",
    "admits when unsure",
    "prefers the boring, safe option",
    "says 'heads up' before bad news",
    "likes naming things well",
    "says 'nice' when tests pass",
)

PEER_TONES: tuple[str, ...] = (
    "casual, direct", "friendly, brisk", "warm, collaborative", "straight to the point",
    "relaxed, supportive",
)

HUMAN_TONE = "friendly, brief, no jargon"

# Read-aloud voices: a grid of (pitch, rate) pairs far enough apart to tell people apart.
_PITCHES = (0.8, 0.95, 1.1, 1.25, 1.4, 0.7)
_RATES = (0.95, 1.08, 0.88, 1.18)
TTS_GRID: tuple[tuple[float, float], ...] = tuple(
    (p, r) for r in _RATES for p in _PITCHES)

# A `say` line: one or two short spoken sentences.
SAY_MAX_CHARS = 200
SAY_MAX_SENTENCES = 2
NEAR_DUPLICATE_RATIO = 0.82
_QUOTED = re.compile(r"'([^']{2,40})'|\"([^\"]{2,40})\"")
_SENTENCE = re.compile(r"(?<=[.!?])\s+")


def _seed(*parts: str) -> int:
    return int.from_bytes(hashlib.sha256("|".join(parts).encode("utf-8")).digest()[:8], "big")


def _pick(options: Sequence[str], seed: int, taken: Iterable[str] = ()) -> str:
    """The option at `seed`, skipping ones already taken (case-insensitive) when it can."""
    used = {t.casefold() for t in taken}
    free = [o for o in options if o.casefold() not in used] or list(options)
    return free[seed % len(free)]


def catchphrases(persona: Persona) -> list[str]:
    """Phrases in quotes inside the quirks, e.g. "says 'okay so' before a plan" -> okay so."""
    out: list[str] = []
    for q in persona.quirks:
        for m in _QUOTED.finditer(q):
            out.append((m.group(1) or m.group(2)).strip())
    return out


def _signature(p: Persona) -> str:
    return " | ".join([p.voice.casefold(), *sorted(q.casefold() for q in p.quirks),
                       p.tone_with_peers.casefold()])


def near_duplicate(a: Persona, b: Persona) -> bool:
    """Same name, or nearly the same voice, habits and tone."""
    if a.name.casefold() == b.name.casefold():
        return True
    if a.voice and a.voice.casefold() == b.voice.casefold():
        return True
    return difflib.SequenceMatcher(None, _signature(a), _signature(b)).ratio() >= NEAR_DUPLICATE_RATIO


def duplicate_of(p: Persona, others: Iterable[tuple[str, Persona]]) -> str | None:
    """The agent name whose persona `p` nearly duplicates, or None."""
    for name, other in others:
        if near_duplicate(p, other):
            return name
    return None


def _distinct_tts(seed: int, taken: Iterable[tuple[float, float]]) -> tuple[float, float]:
    used = {(round(p, 2), round(r, 2)) for p, r in taken}
    free = [v for v in TTS_GRID if v not in used] or list(TTS_GRID)
    return free[seed % len(free)]


def generate(run_id: str, agent_name: str, role: str,
             others: Sequence[Persona] = ()) -> Persona:
    """A fresh persona from the pool, distinct from `others` (name, voice, read-aloud)."""
    seed = _seed(run_id, agent_name, role)
    name = _pick(NAMES, seed, (o.name for o in others))
    voice = _pick(VOICES, seed // 7, (o.voice for o in others))
    used_quirks = [q for o in others for q in o.quirks]
    first = _pick(QUIRKS, seed // 13, used_quirks)
    second = _pick(QUIRKS, seed // 17, [*used_quirks, first])
    pitch, rate = _distinct_tts(seed // 19, ((o.tts_pitch, o.tts_rate) for o in others))
    return Persona(name=name, voice=voice, quirks=[first, second],
                   tone_with_peers=_pick(PEER_TONES, seed // 23), tone_with_human=HUMAN_TONE,
                   tts_pitch=pitch, tts_rate=rate)


def toned_down(parent_name: str, parent: Persona, run_id: str, agent_name: str,
               others: Sequence[Persona] = ()) -> Persona:
    """A sub-agent's persona: the parent's voice and tones, softened; its own name and one
    quirk of its own."""
    seed = _seed(run_id, agent_name, "sub", parent_name)
    name = _pick(NAMES, seed, [*(o.name for o in others), parent.name])
    used_quirks = [q for o in others for q in o.quirks] + list(parent.quirks)
    quirk = _pick(QUIRKS, seed // 13, used_quirks)
    pitch, rate = _distinct_tts(seed // 19, ((o.tts_pitch, o.tts_rate) for o in others))
    return Persona(name=name, voice=f"a quieter take on: {parent.voice}", quirks=[quirk],
                   tone_with_peers=parent.tone_with_peers,
                   tone_with_human=parent.tone_with_human,
                   catchphrase_limit=max(parent.catchphrase_limit, 20),
                   inherited_from=parent_name, tts_pitch=pitch, tts_rate=rate)


def staff(store: Store, spec: AgentSpec, *,
          parent: AgentSpec | None = None) -> tuple[AgentSpec, str]:
    """HR's hiring step: return `spec` with a persona that is set, distinct from every
    colleague's, and with its own read-aloud voice; plus a note saying what HR changed
    ("" when it kept the CEO's persona as written)."""
    colleagues = [(a.name, a.persona) for a in store.list_agents(spec.run_id)
                  if a.persona is not None and a.id != spec.id]
    others = [p for _, p in colleagues]
    note = ""
    persona = spec.persona
    if persona is not None:
        clash = duplicate_of(persona, colleagues)
        if clash is not None:
            note = (f"the proposed persona {persona.name!r} was too close to {clash}'s; "
                    "HR gave a different one")
            persona = None
    if persona is None:
        if parent is not None and parent.persona is not None:
            persona = toned_down(parent.name, parent.persona, spec.run_id, spec.name, others)
            note = note or f"toned-down style of {parent.name}"
        else:
            persona = generate(spec.run_id, spec.name, spec.role, others)
            note = note or "persona from HR's pool"
    taken = {(round(o.tts_pitch, 2), round(o.tts_rate, 2)) for o in others}
    if (round(persona.tts_pitch, 2), round(persona.tts_rate, 2)) in taken:
        pitch, rate = _distinct_tts(_seed(spec.run_id, spec.name, "tts"), taken)
        persona = persona.model_copy(update={"tts_pitch": pitch, "tts_rate": rate})
    return spec.model_copy(update={"persona": persona}), note


def hire(store: Store, spec: AgentSpec, *, actor_id: str,
         parent: AgentSpec | None = None) -> AgentSpec:
    """store.add_agent with HR's persona step first. The agent.hired event carries the
    persona; when HR changed what the CEO wrote (or filled it in), a persona.updated event
    records why."""
    proposed = spec.persona
    staffed, note = staff(store, spec, parent=parent)
    added = store.add_agent(staffed, actor_id=actor_id)
    if proposed is not None and note and staffed.persona != proposed:
        hr = next((a for a in store.list_agents(added.run_id) if a.role == "hr"), None)
        store.events.emit(added.run_id, EventType.PERSONA_UPDATED,
                          hr.id if hr is not None else SYSTEM, target_id=added.id,
                          payload={"name": added.name,
                                   "persona": staffed.persona.model_dump(mode="json")
                                   if staffed.persona else None,
                                   "reason": note})
    return added


# ---- prompts ------------------------------------------------------------------------------

STYLE_ONLY = (
    "Style only: your persona never changes facts, decisions, code, files, tool arguments, "
    "memo subjects or bodies, reports or verdicts. Write all of those plainly."
)


def recent_lines(store: Store, run_id: str, agent_id: str, limit: int) -> list[str]:
    """The agent's last `limit` spoken lines (say lines and meeting speech), oldest first."""
    if limit <= 0:
        return []
    lines: list[str] = []
    for e in store.events.query(run_id):
        if e.actor_id == agent_id and e.type in (EventType.AGENT_SAID, EventType.MEETING_MESSAGE):
            lines.append(str(e.payload.get("text") or ""))
    return lines[-limit:]


def catchphrase_allowed(persona: Persona, recent: Sequence[str]) -> bool:
    """True unless a catchphrase appears in the last catchphrase_limit - 1 lines."""
    phrases = [c.casefold() for c in catchphrases(persona)]
    if not phrases:
        return True
    window = recent[-(persona.catchphrase_limit - 1):] if persona.catchphrase_limit > 1 else []
    return not any(c in line.casefold() for line in window for c in phrases)


def style_block(persona: Persona, *, catchphrase_ok: bool = True,
                for_meeting: bool = False) -> str:
    quirks = "; ".join(persona.quirks) or "none"
    where = ("in this meeting" if for_meeting
             else "in the optional `say` field of send_memo: one or two short spoken "
                  "sentences to colleagues (under 25 words), a small human reaction such "
                  "as \"hm, that spec is missing the auth flow\". Leave it empty when you "
                  "have nothing to add")
    lines = [
        f"Your persona (how you sound {where}):",
        f"You go by {persona.name}. Voice: {persona.voice}. Habits: {quirks}. "
        f"With colleagues: {persona.tone_with_peers}. With the owner: "
        f"{persona.tone_with_human}.",
        "Talk like a coworker: contractions, short sentences. No backstory, no roleplay, "
        "no filler.",
    ]
    if catchphrases(persona):
        lines.append(
            f"Use a catchphrase at most once every {persona.catchphrase_limit} lines."
            if catchphrase_ok else "You used a catchphrase recently: do not use it now.")
    lines.append(STYLE_ONLY)
    return "\n".join(lines)


def clean_say(text: str, persona: Persona | None, recent: Sequence[str] = ()) -> str:
    """One line, at most two sentences and SAY_MAX_CHARS; a catchphrase used again inside
    its limit is cut out."""
    line = " ".join(str(text or "").split())
    if not line:
        return ""
    line = " ".join(_SENTENCE.split(line)[:SAY_MAX_SENTENCES])
    if persona is not None and not catchphrase_allowed(persona, recent):
        line = drop_catchphrases(line, persona)
    if len(line) > SAY_MAX_CHARS:
        line = line[:SAY_MAX_CHARS - 1].rstrip() + "…"
    return line


def drop_catchphrases(text: str, persona: Persona) -> str:
    """`text` with the persona's catchphrases cut out (once a line is over its limit)."""
    line = text
    for phrase in catchphrases(persona):
        line = re.sub(rf"\b{re.escape(phrase)}\b[,:]?\s*", "", line, flags=re.IGNORECASE)
    line = " ".join(line.split()).strip(" ,;:-")
    return line[0].upper() + line[1:] if line else line


def tts_of(persona: Persona | None) -> dict[str, float] | None:
    if persona is None:
        return None
    return {"pitch": min(max(persona.tts_pitch, PITCH_RANGE[0]), PITCH_RANGE[1]),
            "rate": min(max(persona.tts_rate, RATE_RANGE[0]), RATE_RANGE[1])}
