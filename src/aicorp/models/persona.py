"""Agent persona: how an agent sounds, never what it does (docs/agent-voice-and-meetings.md).

A persona is style only. It shapes two things: the optional `say` line an agent attaches to
a memo, and its speech in meetings. It never reaches files, code, tool arguments, memo
subjects or bodies, reports, or the tester's verdict. It is stored with the agent's row in
the org chart, so it survives restarts, shows in the event log (agent.hired,
persona.updated) and the owner can edit it.
"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

MAX_QUIRKS = 2
# Read-aloud ranges (Web Speech accepts pitch 0..2 and rate 0.1..10; these stay pleasant).
PITCH_RANGE = (0.7, 1.4)
RATE_RANGE = (0.85, 1.2)


def _one_line(value: object, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit].strip()


class Persona(BaseModel):
    name: str = Field(description="A human first name the agent goes by, e.g. 'Maya'. "
                                  "Must differ from every other agent's.")
    voice: str = Field(description="How they talk, in a few words, e.g. 'calm, dry humor, "
                                   "thinks out loud'.")
    quirks: list[str] = Field(default_factory=list, description=(
        "At most 2 small habits, e.g. \"says 'okay so' before a plan\". Put a catchphrase "
        "in single quotes; it is used at most once per catchphrase_limit messages."))
    tone_with_peers: str = Field(default="casual, direct")
    tone_with_human: str = Field(default="friendly, brief, no jargon")
    catchphrase_limit: int = Field(default=20, ge=1, le=200, description=(
        "A catchphrase is used at most once per this many messages."))
    # Set by HR for a sub-agent: the parent whose style this one tones down.
    inherited_from: str | None = None
    # Read-aloud voice; HR keeps it distinct from everyone else's in the company.
    tts_pitch: float = Field(default=1.0, ge=PITCH_RANGE[0], le=PITCH_RANGE[1])
    tts_rate: float = Field(default=1.0, ge=RATE_RANGE[0], le=RATE_RANGE[1])

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = _one_line(v, 24)
        if not v:
            raise ValueError("a persona needs a name")
        return v

    @field_validator("voice", "tone_with_peers", "tone_with_human")
    @classmethod
    def _short(cls, v: str) -> str:
        return _one_line(v, 80)

    @field_validator("quirks")
    @classmethod
    def _quirks(cls, v: list[str]) -> list[str]:
        out = [q for q in (_one_line(x, 80) for x in v) if q]
        return list(dict.fromkeys(out))[:MAX_QUIRKS]
