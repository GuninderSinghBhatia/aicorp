"""GET /api/voice/config (stream S3): env config, fallbacks, stable per-role voices."""

from __future__ import annotations

import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aicorp.api import voice
from aicorp.api.schemas import VoiceConfig

STANDARD_ROLES = ["ceo", "planner", "builder", "fixer", "tester", "hr",
                  "script_writer", "video_editor", "social_manager"]
ENV_NAMES = ["AICORP_VOICE_STT", "AICORP_VOICE_TTS", "AICORP_VOICE_LANG"]


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    app = FastAPI()
    app.include_router(voice.router)
    return TestClient(app)


def test_defaults(client: TestClient) -> None:
    r = client.get("/api/voice/config")
    assert r.status_code == 200
    body = r.json()
    cfg = VoiceConfig.model_validate(body)
    assert cfg.stt == "browser" and cfg.tts == "browser"
    assert cfg.lang == "en-US"
    assert cfg.push_to_talk_key == "Space"
    assert set(body) == {"stt", "tts", "push_to_talk_key", "lang", "voices"}


def test_env_overrides(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AICORP_VOICE_STT", "off")
    monkeypatch.setenv("AICORP_VOICE_TTS", " OFF ")
    monkeypatch.setenv("AICORP_VOICE_LANG", "de-DE")
    body = client.get("/api/voice/config").json()
    assert body["stt"] == "off" and body["tts"] == "off" and body["lang"] == "de-DE"
    monkeypatch.setenv("AICORP_VOICE_STT", "browser")
    monkeypatch.delenv("AICORP_VOICE_TTS")
    body = client.get("/api/voice/config").json()
    assert body["stt"] == "browser" and body["tts"] == "browser"


@pytest.mark.parametrize("name", ["AICORP_VOICE_STT", "AICORP_VOICE_TTS"])
def test_invalid_mode_falls_back_with_warning(client: TestClient, monkeypatch: pytest.MonkeyPatch,
                                              caplog: pytest.LogCaptureFixture, name: str) -> None:
    monkeypatch.setenv(name, "whisper-cloud")
    with caplog.at_level(logging.WARNING, logger="aicorp.api.voice"):
        r = client.get("/api/voice/config")
    assert r.status_code == 200
    body = r.json()
    assert body["stt"] == "browser" and body["tts"] == "browser"
    assert any(name in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize("bad", ["english please", "<script>", "e", "en_US!"])
def test_invalid_lang_falls_back_with_warning(client: TestClient, monkeypatch: pytest.MonkeyPatch,
                                              caplog: pytest.LogCaptureFixture, bad: str) -> None:
    monkeypatch.setenv("AICORP_VOICE_LANG", bad)
    with caplog.at_level(logging.WARNING, logger="aicorp.api.voice"):
        body = client.get("/api/voice/config").json()
    assert body["lang"] == "en-US"
    assert any("AICORP_VOICE_LANG" in rec.getMessage() for rec in caplog.records)


def test_empty_env_is_default_without_warning(client: TestClient, monkeypatch: pytest.MonkeyPatch,
                                              caplog: pytest.LogCaptureFixture) -> None:
    for name in ENV_NAMES:
        monkeypatch.setenv(name, "")
    with caplog.at_level(logging.WARNING, logger="aicorp.api.voice"):
        body = client.get("/api/voice/config").json()
    assert (body["stt"], body["tts"], body["lang"]) == ("browser", "browser", "en-US")
    assert not caplog.records


def test_voices_stable_distinct_and_sane(client: TestClient) -> None:
    first = client.get("/api/voice/config").json()["voices"]
    second = client.get("/api/voice/config").json()["voices"]
    assert first == second
    assert set(STANDARD_ROLES) <= set(first)
    pairs = [(first[r]["pitch"], first[r]["rate"]) for r in STANDARD_ROLES]
    assert len(set(pairs)) == len(pairs), "each standard role needs its own voice"
    for role in STANDARD_ROLES:
        assert set(first[role]) == {"pitch", "rate"}
        assert 0.5 <= first[role]["pitch"] <= 1.5
        assert 0.8 <= first[role]["rate"] <= 1.3


def test_voices_are_copies(client: TestClient) -> None:
    cfg = voice.voice_config({})
    cfg.voices["ceo"]["pitch"] = 9.0
    assert voice.ROLE_VOICES["ceo"]["pitch"] != 9.0
    assert client.get("/api/voice/config").json()["voices"]["ceo"]["pitch"] != 9.0


def test_no_secrets_and_no_audio_endpoints(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    text = client.get("/api/voice/config").text
    assert "sk-should-not-leak" not in text and "key\"" not in text.replace("push_to_talk_key", "")
    paths = {getattr(r, "path", "") for r in voice.router.routes}
    methods = {m for r in voice.router.routes for m in getattr(r, "methods", set())}
    assert paths == {"/api/voice/config"}
    assert methods <= {"GET", "HEAD"}
    assert client.post("/api/voice/config").status_code == 405
