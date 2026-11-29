"""Sign in with ChatGPT (plan usage for locally run apps), against a fake OpenAI.

Contract: developers.openai.com/siwc/token-sharing-open-source (sign-in, sessions)."""

from __future__ import annotations

import json
import os
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from aicorp.chatgpt import (
    AGENT_NAME,
    AUTHORIZE_URL,
    PLAN_SCOPE,
    REVOKE_URL,
    TOKEN_URL,
    ChatGPTAuth,
    ChatGPTError,
)

REDIRECT = "http://127.0.0.1:8765/auth/callback"
ISSUED = "oaiapp_issued123"
SCOPES = f"{PLAN_SCOPE} email offline_access openid profile resource.invoke"


class FakeOpenAI:
    """Token, revoke and models endpoints; signs ID tokens with a test RSA key."""

    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.nonce = ""
        self.scope = SCOPES
        self.sub = "user-sub-1"
        self.counter = 0
        self.token_error: str | None = None

    def id_token(self, aud: str, *, nonce: str, key: Any = None, iss: str = "https://auth.openai.com") -> str:
        now = int(time.time())
        return jwt.encode({"iss": iss, "aud": aud, "sub": self.sub, "email": "owner@example.com",
                           "nonce": nonce, "iat": now, "exp": now + 3600},
                          key or self.key, algorithm="RS256", headers={"kid": "k1"})

    def handler(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()} if req.content else {}
        self.requests.append((url, form))
        if url == TOKEN_URL:
            if self.token_error:
                return httpx.Response(400, json={"error": self.token_error})
            self.counter += 1
            body = {"access_token": f"at-{self.counter}", "refresh_token": f"rt-{self.counter}",
                    "token_type": "Bearer", "expires_in": 3600, "scope": self.scope}
            if form.get("grant_type") == "authorization_code":
                body["id_token"] = self.id_token(form["client_id"], nonce=self.nonce)
            return httpx.Response(200, json=body)
        if url == REVOKE_URL:
            return httpx.Response(200)
        if url.endswith("/v1/models"):
            return httpx.Response(200, json={"models": [
                {"slug": "gpt-6.1-sol", "display_name": "GPT-6.1 Sol", "visibility": "list"},
                {"slug": "hidden-x", "display_name": "x", "visibility": "hide"}]})
        return httpx.Response(404)


@pytest.fixture
def fake() -> FakeOpenAI:
    return FakeOpenAI()


def make_auth(tmp_path: Any, fake: FakeOpenAI, **kw: Any) -> ChatGPTAuth:
    return ChatGPTAuth(tmp_path, http=httpx.Client(transport=httpx.MockTransport(fake.handler)),
                       signing_key_for=lambda token: fake.key.public_key(), **kw)


def sign_in(auth: ChatGPTAuth, fake: FakeOpenAI, *, client_id: str | None = ISSUED) -> dict[str, Any]:
    q = parse_qs(urlparse(auth.start(REDIRECT)).query)
    fake.nonce = q["nonce"][0]
    params = {"code": "the-code", "state": q["state"][0], "scope": SCOPES}
    if client_id:
        params["client_id"] = client_id
    return auth.finish(params)


def test_start_builds_the_documented_authorize_url(tmp_path: Any, fake: FakeOpenAI) -> None:
    auth = make_auth(tmp_path, fake)
    url = auth.start(REDIRECT)
    assert url.startswith(AUTHORIZE_URL + "?")
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert q["client_id"] == "dynamic_agent_client"
    assert q["agent_name_hint"] == AGENT_NAME
    assert q["ext_agent_host_id"].startswith("urn:uuid:")
    assert q["response_type"] == "code"
    assert q["redirect_uri"] == REDIRECT
    assert set(q["scope"].split()) == {"openid", "profile", "email", "offline_access",
                                       "resource.invoke", PLAN_SCOPE}
    assert q["resource"] == "https://api.openai.com/v1"
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) >= 43
    assert q["state"] and q["nonce"] and q["state"] != q["nonce"]


def test_host_id_is_stable_and_opaque(tmp_path: Any, fake: FakeOpenAI) -> None:
    a = make_auth(tmp_path, fake).host_id()
    assert a == make_auth(tmp_path, fake).host_id()
    assert "owner" not in a and "@" not in a


def test_redirect_must_be_loopback_auth_callback(tmp_path: Any, fake: FakeOpenAI) -> None:
    auth = make_auth(tmp_path, fake)
    for bad in ("http://localhost:8765/auth/callback", "http://127.0.0.1:8765/callback",
                "https://127.0.0.1:8765/auth/callback", "http://10.0.0.2:8765/auth/callback"):
        with pytest.raises(ChatGPTError):
            auth.start(bad)


def test_first_sign_in_exchanges_validates_and_saves(tmp_path: Any, fake: FakeOpenAI) -> None:
    auth = make_auth(tmp_path, fake)
    st = sign_in(auth, fake)
    assert st["connected"] and st["plan"] and st["email"] == "owner@example.com"
    url, form = fake.requests[-1]
    assert url == TOKEN_URL
    assert form["grant_type"] == "authorization_code" and form["client_id"] == ISSUED
    assert form["redirect_uri"] == REDIRECT and form["resource"] == "https://api.openai.com/v1"
    assert form["code_verifier"] and "client_secret" not in form
    saved = json.loads((tmp_path / "secrets" / "chatgpt.json").read_text())
    assert saved["client_id"] == ISSUED and saved["subject"] == "user-sub-1"
    assert saved["access_token"] == "at-1" and PLAN_SCOPE in saved["scopes"]
    if os.name != "nt":
        assert oct((tmp_path / "secrets" / "chatgpt.json").stat().st_mode & 0o777) == "0o600"
    assert auth.access_token() == "at-1"


def test_wrong_state_is_rejected_without_exchanging(tmp_path: Any, fake: FakeOpenAI) -> None:
    auth = make_auth(tmp_path, fake)
    auth.start(REDIRECT)
    with pytest.raises(ChatGPTError, match="state"):
        auth.finish({"code": "c", "state": "forged", "client_id": ISSUED})
    assert not any(u == TOKEN_URL for u, _ in fake.requests)


def test_declined_consent_is_reported(tmp_path: Any, fake: FakeOpenAI) -> None:
    auth = make_auth(tmp_path, fake)
    q = parse_qs(urlparse(auth.start(REDIRECT)).query)
    with pytest.raises(ChatGPTError, match="declined"):
        auth.finish({"error": "access_denied", "state": q["state"][0]})


def test_new_registration_without_issued_client_id_is_incomplete(tmp_path: Any, fake: FakeOpenAI) -> None:
    with pytest.raises(ChatGPTError, match="client"):
        sign_in(make_auth(tmp_path, fake), fake, client_id=None)


def test_without_the_plan_scope_it_is_not_connected(tmp_path: Any, fake: FakeOpenAI) -> None:
    fake.scope = "openid profile email offline_access"
    with pytest.raises(ChatGPTError, match="plan"):
        sign_in(make_auth(tmp_path, fake), fake)
    assert make_auth(tmp_path, fake).status()["connected"] is False


def test_a_forged_id_token_is_rejected(tmp_path: Any, fake: FakeOpenAI) -> None:
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    auth = make_auth(tmp_path, fake)
    q = parse_qs(urlparse(auth.start(REDIRECT)).query)
    fake.nonce = q["nonce"][0]
    real = fake.id_token
    fake.id_token = lambda aud, nonce: real(aud, nonce=nonce, key=other)  # type: ignore[method-assign]
    with pytest.raises(ChatGPTError):
        auth.finish({"code": "c", "state": q["state"][0], "client_id": ISSUED})
    assert not (tmp_path / "secrets" / "chatgpt.json").exists()


def test_a_wrong_nonce_is_rejected(tmp_path: Any, fake: FakeOpenAI) -> None:
    auth = make_auth(tmp_path, fake)
    q = parse_qs(urlparse(auth.start(REDIRECT)).query)
    fake.nonce = "not-the-nonce"
    with pytest.raises(ChatGPTError):
        auth.finish({"code": "c", "state": q["state"][0], "client_id": ISSUED})


def test_expired_access_token_is_refreshed_with_the_issued_client(tmp_path: Any, fake: FakeOpenAI) -> None:
    clock = [time.time()]
    auth = make_auth(tmp_path, fake, now=lambda: clock[0])
    sign_in(auth, fake)
    clock[0] += 3600  # past expiry
    assert auth.access_token() == "at-2"
    url, form = fake.requests[-1]
    assert url == TOKEN_URL and form["grant_type"] == "refresh_token"
    assert form["client_id"] == ISSUED and form["refresh_token"] == "rt-1"
    assert form["resource"] == "https://api.openai.com/v1" and "scope" not in form
    saved = json.loads((tmp_path / "secrets" / "chatgpt.json").read_text())
    assert saved["refresh_token"] == "rt-2"  # the rotated token is kept


def test_refresh_failure_signs_out_cleanly(tmp_path: Any, fake: FakeOpenAI) -> None:
    clock = [time.time()]
    auth = make_auth(tmp_path, fake, now=lambda: clock[0])
    sign_in(auth, fake)
    clock[0] += 3600
    fake.token_error = "invalid_grant"
    with pytest.raises(ChatGPTError, match="sign in"):
        auth.access_token()
    assert auth.status()["connected"] is False


def test_sign_out_revokes_and_keeps_the_registration(tmp_path: Any, fake: FakeOpenAI) -> None:
    auth = make_auth(tmp_path, fake)
    sign_in(auth, fake)
    auth.sign_out()
    url, form = fake.requests[-1]
    assert url == REVOKE_URL and form["token"] == "rt-1" and form["client_id"] == ISSUED
    assert form["token_type_hint"] == "refresh_token"
    assert auth.status()["connected"] is False
    # a later sign-in reuses the issued client and hints the account
    q = {k: v[0] for k, v in parse_qs(urlparse(auth.start(REDIRECT)).query).items()}
    assert q["client_id"] == ISSUED and "agent_name_hint" not in q
    assert q.get("login_hint") == "owner@example.com"


def test_models_lists_only_visible_ones(tmp_path: Any, fake: FakeOpenAI) -> None:
    auth = make_auth(tmp_path, fake)
    sign_in(auth, fake)
    assert auth.models() == [{"slug": "gpt-6.1-sol", "display_name": "GPT-6.1 Sol"}]
    url, _ = fake.requests[-1]
    assert url == "https://api.openai.com/v1/models"


def test_tokens_never_appear_in_status(tmp_path: Any, fake: FakeOpenAI) -> None:
    auth = make_auth(tmp_path, fake)
    sign_in(auth, fake)
    text = json.dumps(auth.status())
    assert "at-1" not in text and "rt-1" not in text and "eyJ" not in text
