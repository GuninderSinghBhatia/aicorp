"""Voice settings for the browser (stream S3 implements). FROZEN: `router` exists and serves
GET /api/voice/config -> schemas.VoiceConfig.

Builder's call (V4 Phase 0): speech runs in the browser (Web Speech API: SpeechRecognition
for the owner's push-to-talk, speechSynthesis for agents' meeting lines). The aicorp server
never receives audio and needs no speech API key (but the browser's recogniser may not be
local: Chrome and Edge send microphone audio to the vendor's cloud speech service); recognised text is sent with
POST /api/runs/{id}/say {"text": ..., "source": "voice"}.

Config comes from the environment: AICORP_VOICE_STT / AICORP_VOICE_TTS ("browser" or
"off", default "browser"), AICORP_VOICE_LANG (default "en-US"). `voices` gives every
known speaker (ceo, planner, builder, ...; any name via a stable hash) its own pitch/rate
so the same agent always sounds the same.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from typing import Literal, cast

from fastapi import APIRouter

from aicorp.api.schemas import VoiceConfig

logger = logging.getLogger("aicorp.api.voice")

router = APIRouter()

Mode = Literal["browser", "off"]
MODES: tuple[Mode, ...] = ("browser", "off")
DEFAULT_MODE: Mode = "browser"
DEFAULT_LANG = "en-US"
# BCP 47-ish: "en", "en-US", "zh-Hant-TW", "es-419".
_LANG_RE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3}$")

# Stable, pairwise distinct (pitch, rate) per standard role. Web Speech ranges are
# pitch 0..2 and rate 0.1..10; these stay in a comfortable 0.8..1.3 / 0.9..1.15 band.
ROLE_VOICES: dict[str, dict[str, float]] = {
    "ceo": {"pitch": 0.85, "rate": 0.95},
    "planner": {"pitch": 1.00, "rate": 1.00},
    "builder": {"pitch": 0.95, "rate": 1.08},
    "fixer": {"pitch": 1.10, "rate": 1.05},
    "tester": {"pitch": 1.20, "rate": 1.00},
    "hr": {"pitch": 1.25, "rate": 0.92},
    "script_writer": {"pitch": 1.05, "rate": 0.95},
    "video_editor": {"pitch": 0.90, "rate": 1.12},
    "social_manager": {"pitch": 1.30, "rate": 1.10},
}


def _mode(env: Mapping[str, str], name: str) -> Mode:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return DEFAULT_MODE
    value = raw.strip().lower()
    if value in MODES:
        return cast(Mode, value)
    logger.warning("%s=%r is not one of %s; using %r", name, raw, "/".join(MODES), DEFAULT_MODE)
    return DEFAULT_MODE


def _lang(env: Mapping[str, str]) -> str:
    raw = env.get("AICORP_VOICE_LANG")
    if raw is None or raw.strip() == "":
        return DEFAULT_LANG
    value = raw.strip()
    if _LANG_RE.match(value):
        return value
    logger.warning("AICORP_VOICE_LANG=%r is not a language tag; using %r", raw, DEFAULT_LANG)
    return DEFAULT_LANG


def voice_config(env: Mapping[str, str] | None = None) -> VoiceConfig:
    """Build the VoiceConfig from env (os.environ by default). Never raises on bad values."""
    env = os.environ if env is None else env
    return VoiceConfig(
        stt=_mode(env, "AICORP_VOICE_STT"),
        tts=_mode(env, "AICORP_VOICE_TTS"),
        lang=_lang(env),
        voices={name: dict(v) for name, v in ROLE_VOICES.items()},
    )


@router.get("/api/voice/config", response_model=VoiceConfig)
def get_voice_config() -> VoiceConfig:
    """Read on every request so env changes apply without a restart."""
    return voice_config()
