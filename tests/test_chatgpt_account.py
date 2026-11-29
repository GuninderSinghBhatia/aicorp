"""ChatGPT in the account API: start sign-in, the loopback callback, sign-out, models per seat,
and the start-run guard per provider."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from aicorp import chatgpt
from aicorp.api.app import create_app
from aicorp.chatgpt import ChatGPTError
from aicorp.config import Settings


class FakeAuth:
    def __init__(self) -> None:
        self.connected = False
        self.started: list[str] = []
        self.finished: list[dict[str, str]] = []
        self.signed_out = False
        self.fail: str | None = None

    def start(self, redirect_uri: str) -> str:
        chatgpt.check_redirect(redirect_uri)
        self.started.append(redirect_uri)
        return f"{chatgpt.AUTHORIZE_URL}?redirect_uri={redirect_uri}"

    def finish(self, params: dict[str, str]) -> dict[str, Any]:
        self.finished.append(params)
        if self.fail:
            raise ChatGPTError(self.fail)
        self.connected = True
        return self.status()

    def status(self) -> dict[str, Any]:
        return {"connected": self.connected, "email": "owner@example.com" if self.connected else "",
                "plan": self.connected, "registered": self.connected}

    def sign_out(self) -> bool:
        self.signed_out = True
        self.connected = False
        return True

    def models(self) -> list[dict[str, str]]:
        return [{"slug": "gpt-6.1-sol", "display_name": "GPT-6.1 Sol"}] if self.connected else []


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeAuth:
    f = FakeAuth()
    monkeypatch.setattr(chatgpt, "auth_for", lambda home: f)
    return f


@pytest.fixture
def client(settings: Settings, fake: FakeAuth) -> Iterator[TestClient]:
    settings.role_models = Settings(home=settings.home).role_models  # real defaults
    app = create_app(settings, fake=False, poll_interval_s=0.02)
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        yield c


def test_account_reports_chatgpt(client: TestClient) -> None:
    a = client.get("/api/account").json()
    assert a["chatgpt"]["connected"] is False
    assert not any(m["id"].startswith("chatgpt:") for m in a["models"])


def test_start_returns_an_authorize_url_with_this_servers_loopback_callback(client: TestClient, fake: FakeAuth) -> None:
    r = client.post("/api/account/chatgpt/start", json={})
    assert r.status_code == 200
    assert r.json()["url"].startswith(chatgpt.AUTHORIZE_URL)
    assert fake.started == ["http://127.0.0.1:8765/auth/callback"]


def test_start_refuses_a_non_loopback_address(settings: Settings, fake: FakeAuth) -> None:
    app = create_app(settings, fake=False, poll_interval_s=0.02)
    with TestClient(app, base_url="http://localhost:8765") as c:
        r = c.post("/api/account/chatgpt/start", json={})
    assert r.status_code == 409 and "127.0.0.1" in r.json()["detail"]
    assert fake.started == []


def test_callback_finishes_and_shows_a_page(client: TestClient, fake: FakeAuth) -> None:
    r = client.get("/auth/callback", params={"code": "c", "state": "s", "client_id": "oaiapp_1"})
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "connected" in r.text.lower()
    assert fake.finished == [{"code": "c", "state": "s", "client_id": "oaiapp_1"}]
    assert "c" not in r.headers.get("location", "")
    a = client.get("/api/account").json()
    assert a["chatgpt"]["connected"] and a["chatgpt"]["email"] == "owner@example.com"
    assert {"id": "chatgpt:gpt-6.1-sol", "label": "ChatGPT · GPT-6.1 Sol"}.items() <= next(
        m for m in a["models"] if m["id"] == "chatgpt:gpt-6.1-sol").items()


def test_callback_error_is_shown_not_raised(client: TestClient, fake: FakeAuth) -> None:
    fake.fail = "you declined the ChatGPT sign-in"
    r = client.get("/auth/callback", params={"error": "access_denied", "state": "s"})
    assert r.status_code == 400 and "declined" in r.text


def test_callback_escapes_what_it_shows(client: TestClient, fake: FakeAuth) -> None:
    fake.fail = "<script>alert(1)</script>"
    r = client.get("/auth/callback", params={"state": "s"})
    assert "<script>alert(1)" not in r.text


def test_sign_out(client: TestClient, fake: FakeAuth) -> None:
    fake.connected = True
    r = client.post("/api/account/chatgpt/sign-out", json={})
    assert r.status_code == 200 and fake.signed_out
    assert r.json()["chatgpt"]["connected"] is False


def test_models_accept_chatgpt_slugs(client: TestClient, fake: FakeAuth, settings: Settings) -> None:
    fake.connected = True
    r = client.put("/api/account/models", json={"role_models": {"default": "chatgpt:gpt-6.1-sol"}})
    assert r.status_code == 200, r.text
    assert settings.role_models["default"] == "chatgpt:gpt-6.1-sol"
    assert client.put("/api/account/models",
                      json={"role_models": {"default": "chatgpt:../../etc"}}).status_code == 422


def test_start_run_guard_checks_each_provider(client: TestClient, fake: FakeAuth, settings: Settings) -> None:
    settings.role_models = {"ceo": "chatgpt:gpt-6.1-sol", "tester": "chatgpt:gpt-6.1-sol",
                            "default": "chatgpt:gpt-6.1-sol"}
    r = client.post("/api/runs", json={"goal": "x"})
    assert r.status_code == 409 and "ChatGPT" in r.json()["detail"]
    assert client.get("/api/account").json()["needs_connection"] is True
    fake.connected = True
    assert client.get("/api/account").json()["needs_connection"] is False
