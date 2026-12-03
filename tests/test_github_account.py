"""GitHub connection for project backups (github_account.py). No network: GitHub is a
fake transport; the keyring is the in-memory one from conftest."""

from __future__ import annotations

from typing import Any

import pytest

from aicorp import credentials, github_account as gh
from aicorp.config import Settings

TOKEN = "github_pat_" + "A" * 70 + "wxyz"


def fake_transport(login: str = "me", orgs: tuple[str, ...] = ("acme",), status: int = 200):
    calls: list[tuple[str, str, dict[str, str]]] = []

    def t(method: str, url: str, headers: dict[str, str], body: Any) -> tuple[int, Any]:
        calls.append((method, url, headers))
        if url.endswith("/user"):
            return status, ({"login": login} if status == 200 else {"message": "Bad credentials"})
        name = url.rsplit("/", 1)[-1]
        return (200, {"login": name}) if name in orgs else (404, {"message": "Not Found"})

    t.calls = calls  # type: ignore[attr-defined]
    return t


def test_token_shape_is_checked(settings: Settings) -> None:
    with pytest.raises(gh.TokenError):
        gh.save_token(settings.home, "sk-ant-api03-" + "A" * 40)
    with pytest.raises(gh.TokenError):
        gh.save_token(settings.home, "ghp_short")
    assert gh.token(settings.home) is None


def test_save_read_clear_keyring(settings: Settings) -> None:
    assert gh.save_token(settings.home, TOKEN) == "keyring"
    assert gh.token(settings.home) == TOKEN
    st = gh.status(settings.home)
    assert st["hint"] == "…wxyz" and st["has_token"] and TOKEN not in str(st)
    assert gh.clear_token(settings.home) is True
    assert gh.token(settings.home) is None


def test_file_fallback_when_no_keyring(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "_keyring", lambda: None)
    assert gh.save_token(settings.home, TOKEN) == "file"
    assert (settings.home / "secrets" / "github.token").read_text(encoding="utf-8") == TOKEN
    assert gh.status(settings.home)["method"] == "file"
    assert gh.clear_token(settings.home) is True
    assert not (settings.home / "secrets" / "github.token").exists()


def test_config_round_trip_and_ready(settings: Settings) -> None:
    assert gh.load_config(settings.home)["owner"] == "" and not gh.load_config(settings.home)["enabled"]
    gh.save_config(settings.home, owner="@acme", enabled=True)
    cfg = gh.load_config(settings.home)
    assert (cfg["owner"], cfg["enabled"]) == ("acme", True)
    assert gh.ready(settings.home) is None, "no token yet"
    gh.save_token(settings.home, TOKEN)
    assert gh.ready(settings.home) == (TOKEN, "acme")
    gh.save_config(settings.home, enabled=False)
    assert gh.ready(settings.home) is None
    with pytest.raises(gh.TokenError):
        gh.save_config(settings.home, owner="not a name!")


def test_connection_test_user_org_and_bad_token(settings: Settings) -> None:
    gh.save_token(settings.home, TOKEN)
    gh.save_config(settings.home, owner="me")
    assert gh.test(settings.home, transport=fake_transport()) == {"ok": True, "owner": "me", "owner_kind": "user"}
    gh.save_config(settings.home, owner="acme")
    assert gh.test(settings.home, transport=fake_transport())["owner_kind"] == "org"
    gh.save_config(settings.home, owner="other")
    out = gh.test(settings.home, transport=fake_transport())
    assert out["ok"] is False and "neither" in out["error"]
    out = gh.test(settings.home, transport=fake_transport(status=401))
    assert out["ok"] is False and "did not accept" in out["error"]


def test_connection_test_needs_setup(settings: Settings) -> None:
    assert gh.test(settings.home, transport=fake_transport())["ok"] is False


# ---- API -------------------------------------------------------------------------------


def _client(settings: Settings):  # noqa: ANN202
    from fastapi.testclient import TestClient

    from aicorp.api.app import create_app

    return TestClient(create_app(settings, fake=True, demo="todo", poll_interval_s=0.02),
                      base_url="http://127.0.0.1")


def test_api_save_status_and_disconnect(settings: Settings) -> None:
    with _client(settings) as c:
        st = c.get("/api/account/github").json()
        assert st["connected"] is False and st["enabled"] is False
        r = c.post("/api/account/github", json={"token": "nope"})
        assert r.status_code == 422 and "github_pat_" in r.json()["detail"]
        r = c.post("/api/account/github", json={"token": TOKEN, "owner": "acme", "enabled": True})
        body = r.json()
        assert r.status_code == 200 and body["connected"] and body["enabled"]
        assert body["hint"] == "…wxyz" and TOKEN not in r.text
        assert "agent_code_on_host" in body
        body = c.request("DELETE", "/api/account/github", json={}).json()
        assert body["has_token"] is False and body["enabled"] is False


def test_api_backup_needs_connection(settings: Settings) -> None:
    with _client(settings) as c:
        assert c.post("/api/runs/NOPE/backup", json={}).status_code == 409
        assert c.post("/api/backup/all", json={}).status_code == 409
        c.post("/api/account/github", json={"token": TOKEN, "owner": "acme", "enabled": True})
        assert c.post("/api/runs/NOPE/backup", json={}).status_code == 404


# ---- Connect GitHub: the device sign-in -------------------------------------------------

CLIENT_ID = "Ov23liABCDEFGHIJKLMN"
OAUTH = "gho_" + "C" * 36


def device_transport(answers: list[dict[str, Any]], login: str = "octo"):
    calls: list[tuple[str, str, Any]] = []

    def t(method: str, url: str, headers: dict[str, str], body: Any) -> tuple[int, Any]:
        calls.append((method, url, body))
        if url == gh.DEVICE_CODE_URL:
            assert body == {"client_id": CLIENT_ID, "scope": "repo"}
            return 200, {"device_code": "dev-123", "user_code": "ABCD-1234",
                         "verification_uri": "https://github.com/login/device",
                         "expires_in": 900, "interval": 5}
        if url == gh.TOKEN_URL:
            assert body["device_code"] == "dev-123"
            return 200, answers.pop(0)
        if url.endswith("/user"):
            assert headers["Authorization"] == f"Bearer {OAUTH}"
            return 200, {"login": login}
        if "/applications/" in url and method == "DELETE":
            return 204, None
        return 404, {}

    t.calls = calls  # type: ignore[attr-defined]
    return t


def test_device_sign_in_connects_the_signed_in_account(settings: Settings) -> None:
    with pytest.raises(gh.TokenError, match="Client ID"):
        gh.device_start(settings.home, transport=device_transport([]), background=False)
    gh.save_config(settings.home, client_id=CLIENT_ID)
    tr = device_transport([{"error": "authorization_pending"}, {"error": "slow_down", "interval": 10},
                           {"access_token": OAUTH, "token_type": "bearer"}])
    started = gh.device_start(settings.home, transport=tr, background=False)
    assert started["user_code"] == "ABCD-1234" and "device_code" not in started
    slept: list[int] = []
    gh._device_poll(settings.home, CLIENT_ID, tr, slept.append)
    assert slept == [5, 5, 10], "honours GitHub's interval and slow_down"
    assert gh.device_status()["state"] == "connected"
    st = gh.status(settings.home)
    assert st["connected"] and st["enabled"] and st["owner"] == "octo" and st["login"] == "octo"
    assert st["owner_kind"] == "user" and gh.token(settings.home) == OAUTH


def test_device_sign_in_cancelled(settings: Settings) -> None:
    gh.save_config(settings.home, client_id=CLIENT_ID)
    tr = device_transport([{"error": "access_denied"}])
    gh.device_start(settings.home, transport=tr, background=False)
    gh._device_poll(settings.home, CLIENT_ID, tr, lambda s: None)
    assert gh.device_status()["state"] == "failed" and "cancelled" in gh.device_status()["error"]
    assert gh.token(settings.home) is None


def test_disconnect_revokes_with_the_client_secret(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    gh.save_config(settings.home, client_id=CLIENT_ID, owner="octo", enabled=True)
    gh.save_token(settings.home, OAUTH)
    tr = device_transport([])
    assert gh.disconnect(settings.home, transport=tr) == {"revoked": False}, "no secret: forget only"
    assert gh.token(settings.home) is None and not gh.load_config(settings.home)["enabled"]
    gh.save_token(settings.home, OAUTH)
    monkeypatch.setenv("AICORP_GITHUB_CLIENT_SECRET", "s3cret")
    assert gh.disconnect(settings.home, transport=tr) == {"revoked": True}
    assert any(m == "DELETE" and f"/applications/{CLIENT_ID}/grant" in u for m, u, _ in tr.calls)


def test_api_connect_needs_a_client_id_then_shows_the_code(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    with _client(settings) as c:
        r = c.post("/api/account/github/connect", json={})
        assert r.status_code == 409 and "Client ID" in r.json()["detail"]
        assert c.post("/api/account/github", json={"client_id": "not valid!"}).status_code == 422
        c.post("/api/account/github", json={"client_id": CLIENT_ID})
        tr = device_transport([])
        real_start = gh.device_start
        monkeypatch.setattr(gh, "device_start", lambda home: real_start(home, transport=tr, background=False))
        body = c.post("/api/account/github/connect", json={}).json()
        assert body["signing_in"]["state"] == "waiting"
        assert body["signing_in"]["user_code"] == "ABCD-1234"
        assert "dev-123" not in str(body), "the device code stays on the server"
