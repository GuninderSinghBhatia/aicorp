"""V5 S2: API auth and rate limits (security/auth.RequestGuard, called by api/app.py's
middleware after the V4 Host/Origin checks)."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from aicorp.api.app import create_app
from aicorp.api.runner import ThreadRunController
from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL
from aicorp.security.auth import COOKIE_NAME, RequestGuard, resolve_token

TOKEN = "owner-token-0123456789abcdef"


def _guard(settings: Settings, host: str = "127.0.0.1") -> RequestGuard:
    return RequestGuard(settings, host=host)


def _check(g: RequestGuard, *, headers: dict[str, str] | None = None,
           query: dict[str, str] | None = None, client: str = "1.2.3.4",
           path: str = "/api/runs", method: str = "GET") -> tuple[int, str] | None:
    return g.check(method, path, headers or {}, query or {}, client)


@pytest.fixture(autouse=True)
def _no_env_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AICORP_API_TOKEN", raising=False)


# ---- unit: RequestGuard ----------------------------------------------------------------


def test_loopback_without_token_is_open(settings: Settings) -> None:
    assert _check(_guard(settings)) is None


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "::", "myhost.lan"])
def test_non_loopback_without_token_refuses_everything(settings: Settings, host: str) -> None:
    g = _guard(settings, host)
    for path in ("/", "/api/health", "/api/runs"):
        res = _check(g, path=path)
        assert res is not None and res[0] == 503 and "AICORP_API_TOKEN" in res[1]


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "127.0.0.2"])
def test_loopback_hosts(settings: Settings, host: str) -> None:
    assert _check(_guard(settings, host)) is None


def test_token_required_when_set(settings: Settings) -> None:
    settings.api_token = TOKEN
    g = _guard(settings)
    assert _check(g) == (401, "authentication required")
    assert _check(g, headers={"authorization": "Bearer wrong-token"})[0] == 401  # type: ignore[index]
    assert _check(g, headers={"authorization": f"Bearer {TOKEN}"}) is None
    assert _check(g, headers={"authorization": f"bearer {TOKEN}"}) is None


def test_token_from_env(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AICORP_API_TOKEN", TOKEN)
    assert resolve_token(settings) == TOKEN
    g = _guard(settings, "0.0.0.0")
    assert _check(g)[0] == 401  # type: ignore[index]
    assert _check(g, headers={"authorization": f"Bearer {TOKEN}"}) is None


def test_settings_token_wins_over_env(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AICORP_API_TOKEN", "env-token-zzzzzzzzzzzz")
    settings.api_token = TOKEN
    assert resolve_token(settings) == TOKEN


def test_query_login_sets_an_httponly_cookie(settings: Settings) -> None:
    settings.api_token = TOKEN
    g = _guard(settings)
    assert _check(g, path="/", query={"token": TOKEN}) is None
    cookie = g.login_cookie({"token": TOKEN})
    assert cookie is not None and cookie.startswith(f"{COOKIE_NAME}=")
    low = cookie.lower()
    assert "httponly" in low and "samesite=strict" in low and "path=/" in low
    assert TOKEN not in cookie  # the cookie holds a derived value, never the token
    value = cookie.split(";")[0].split("=", 1)[1]
    assert _check(g, headers={"cookie": f"other=1; {COOKIE_NAME}={value}"}) is None
    assert _check(g, headers={"cookie": f"{COOKIE_NAME}=forged"})[0] == 401  # type: ignore[index]
    assert g.login_cookie({"token": "wrong"}) is None
    assert g.login_cookie({}) is None


def test_no_cookie_without_a_token_configured(settings: Settings) -> None:
    assert _guard(settings).login_cookie({"token": "anything"}) is None


def test_compare_is_constant_time(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    import hmac

    calls: list[int] = []
    real = hmac.compare_digest

    def spy(a, b):  # noqa: ANN001, ANN202
        calls.append(1)
        return real(a, b)

    monkeypatch.setattr("aicorp.security.auth.hmac.compare_digest", spy)
    settings.api_token = TOKEN
    _check(_guard(settings), headers={"authorization": "Bearer x"})
    assert calls


def test_rate_limit_per_client(settings: Settings) -> None:
    settings.api_rate_limit_per_min = 5
    g = _guard(settings)
    for _ in range(5):
        assert _check(g, client="a") is None
    res = _check(g, client="a")
    assert res is not None and res[0] == 429
    assert _check(g, client="b") is None  # other clients are unaffected


def test_rate_limit_window_slides(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    settings.api_rate_limit_per_min = 2
    now = [1000.0]
    monkeypatch.setattr("aicorp.security.auth.time.monotonic", lambda: now[0])
    g = _guard(settings)
    assert _check(g) is None and _check(g) is None
    assert _check(g)[0] == 429  # type: ignore[index]
    now[0] += 61
    assert _check(g) is None


def test_failed_auth_counts_against_the_rate_limit(settings: Settings) -> None:
    settings.api_token = TOKEN
    settings.api_rate_limit_per_min = 3
    g = _guard(settings)
    for _ in range(3):
        assert _check(g, headers={"authorization": "Bearer guess"})[0] == 401  # type: ignore[index]
    assert _check(g, headers={"authorization": f"Bearer {TOKEN}"})[0] == 429  # type: ignore[index]


def test_token_never_echoed_or_logged(settings: Settings, caplog: pytest.LogCaptureFixture) -> None:
    settings.api_token = TOKEN
    g = _guard(settings)
    with caplog.at_level(logging.DEBUG):
        res = _check(g, headers={"authorization": "Bearer nope"})
        _check(g, query={"token": TOKEN})
    assert res is not None and TOKEN not in res[1]
    assert TOKEN not in caplog.text


def test_token_is_registered_for_redaction(settings: Settings) -> None:
    from aicorp.redact import redact

    settings.api_token = TOKEN
    _guard(settings)
    assert TOKEN not in redact(f"GET /?token={TOKEN}")


def test_access_log_filter_scrubs_query_token(settings: Settings) -> None:
    settings.api_token = TOKEN
    _guard(settings)
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1,
                            '%s - "%s %s HTTP/%s" %d',
                            ("127.0.0.1:5000", "GET", f"/?token={TOKEN}", "1.1", 200), None)
    for f in logging.getLogger("uvicorn.access").filters:
        f.filter(rec)
    assert TOKEN not in rec.getMessage()


# ---- through the app (browser UI + SSE keep working with the cookie) ------------------


@pytest.fixture
def app_client(settings: Settings, monkeypatch: pytest.MonkeyPatch
               ) -> Iterator[tuple[TestClient, ThreadRunController]]:
    monkeypatch.setenv("AICORP_SANDBOX", "subprocess")
    settings.sandbox = "subprocess"
    settings.api_token = TOKEN
    ctl = ThreadRunController(settings, fake=True, demo="todo")
    app = create_app(settings, fake=True, demo="todo", controller=ctl, poll_interval_s=0.02)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client, ctl


def test_app_requires_auth(app_client) -> None:  # noqa: ANN001
    client, _ = app_client
    assert client.get("/api/runs").status_code == 401
    assert client.get("/").status_code == 401
    ok = client.get("/api/runs", headers={"Authorization": f"Bearer {TOKEN}"})
    assert ok.status_code == 200


def test_browser_flow_with_cookie(app_client) -> None:  # noqa: ANN001
    client, ctl = app_client
    first = client.get(f"/?token={TOKEN}")
    assert first.status_code == 200
    assert COOKIE_NAME in client.cookies
    assert TOKEN not in first.text
    # the UI's own requests: static files, JSON API, POST, SSE: cookie only
    assert client.get("/app.js").status_code == 200
    assert client.get("/api/runs").status_code == 200
    r = client.post("/api/runs", json={"goal": DEMO_GOAL})
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    assert ctl.wait_idle(run_id, 60)
    with client.stream("GET", f"/api/runs/{run_id}/stream") as s:
        assert s.status_code == 200
        body = ""
        for chunk in s.iter_text():  # the run waits at the approval gate: the stream stays open
            body += chunk
            if "run.started" in body:
                break
    assert "run.started" in body
    client.cookies.clear()
    assert client.get("/api/runs").status_code == 401


def test_non_loopback_bind_without_token_is_refused(settings: Settings) -> None:
    ctl = ThreadRunController(settings, fake=True, demo="todo")
    app = create_app(settings, fake=True, controller=ctl, bind_host="0.0.0.0")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        r = client.get("/api/health")
    assert r.status_code == 503
