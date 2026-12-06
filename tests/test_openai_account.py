"""OpenAI API models for any seat once the owner saves an OpenAI key (no real API call:
the model list is stubbed, and LangChain is only built, never invoked)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from aicorp import account, openai_credentials
from aicorp.api.app import create_app
from aicorp.config import Settings
from aicorp.runtime.llm import LangChainLLM

KEY = "sk-proj-" + "b" * 40 + "wxyz"


@pytest.fixture(autouse=True)
def _models(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(account, "_openai_models", lambda settings: ["gpt-x"])


def _ids(settings: Settings) -> list[str]:
    return [m["id"] for m in account.describe(settings)["models"]]


def test_openai_models_listed_when_key_saved(settings: Settings) -> None:
    assert not [m for m in _ids(settings) if m.startswith("openai:")]
    assert account.describe(settings)["openai"]["connected"] is False
    openai_credentials.save_key(settings.home, KEY)
    d = account.describe(settings)
    entry = next(m for m in d["models"] if m["id"] == "openai:gpt-x")
    assert entry["provider"] == "openai" and entry["label"] == "OpenAI · gpt-x"
    assert d["openai"]["connected"] is True and KEY not in json.dumps(d)


def test_set_models_accepts_openai_ids(settings: Settings) -> None:
    account.set_models(settings, {"default": "openai:gpt-x"}, None)
    assert settings.role_models["default"] == "openai:gpt-x"
    with pytest.raises(ValueError):
        account.set_models(settings, {"default": "openai:bad id"}, None)


def test_missing_connection_named(settings: Settings) -> None:
    settings.role_models["default"] = "openai:gpt-x"
    assert "OpenAI" in account.missing_connections(settings)
    openai_credentials.save_key(settings.home, KEY)
    assert "OpenAI" not in account.missing_connections(settings)


def test_openai_chat_model_gets_saved_key(settings: Settings) -> None:
    from langchain_openai import ChatOpenAI

    openai_credentials.save_key(settings.home, KEY)
    chat = LangChainLLM(settings=settings)._chat_model("openai:gpt-x")
    assert isinstance(chat, ChatOpenAI)
    assert chat.openai_api_key.get_secret_value() == KEY


def test_api_save_and_clear_key(settings: Settings) -> None:
    app = create_app(settings, fake=True, demo="todo", poll_interval_s=0.02)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        r = client.post("/api/account/openai/key", json={"key": KEY})
        assert r.status_code == 200 and r.json()["openai"]["connected"] is True
        assert KEY not in r.text
        bad = client.post("/api/account/openai/key", json={"key": "nope"})
        assert bad.status_code == 422
        r = client.request("DELETE", "/api/account/openai/key", json={})
        assert r.status_code == 200 and r.json()["openai"]["connected"] is False
