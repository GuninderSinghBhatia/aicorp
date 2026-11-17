"""Voice settings for the browser (stream S3 implements). FROZEN: `router` exists and serves
GET /api/voice/config -> schemas.VoiceConfig.

Builder's call (V4 Phase 0): speech runs in the browser (Web Speech API: SpeechRecognition
for the owner's push-to-talk, speechSynthesis for agents' meeting lines). The server never
receives audio and needs no speech API key; recognised text is sent with
POST /api/runs/{id}/say {"text": ..., "source": "voice"}.

Config comes from the environment: AICORP_VOICE_STT / AICORP_VOICE_TTS ("browser" or
"off", default "browser"), AICORP_VOICE_LANG (default "en-US"). `voices` gives every
known speaker (ceo, planner, builder, ...; any name via a stable hash) its own pitch/rate
so the same agent always sounds the same.
"""

from __future__ import annotations

from fastapi import APIRouter

router = APIRouter()
