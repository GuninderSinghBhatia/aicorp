"""API auth and rate limiting (V5). FROZEN signature (Phase 0); S2 implements.

api/app.py's middleware calls RequestGuard.check for every request after the V4 Host /
Origin checks. Return None to allow or (status_code, detail). S2 implements:
settings.api_token bearer auth (Authorization: Bearer, or an HttpOnly same-site cookie the
server sets when the owner opens /?token=<t> once, so the browser UI and EventSource need
no code change); token required when serving on a non-loopback host; constant-time compare;
settings.api_rate_limit_per_min per client (429). Never log or echo the token.

Behaviour (in this order, for every request including static files and SSE):
1. Non-loopback bind (anything but 127.x, localhost, ::1) WITHOUT a token: every request
   gets 503 "refusing to serve ... without an API token". The server starts (so the owner
   sees the message) but serves nothing until AICORP_API_TOKEN (or settings.api_token) is set.
2. Rate limit: at most settings.api_rate_limit_per_min requests per client address in any
   sliding 60 s window, failed logins included (brute force); 429 beyond that. <= 0 = off.
3. With a token (settings.api_token, else the AICORP_API_TOKEN env var; config.py is
   frozen, so the env var is read here), a request is allowed when it carries
   `Authorization: Bearer <token>`, the session cookie, or `?token=<token>`; else 401.
   The cookie (aicorp_session) holds HMAC-SHA256(token, "aicorp-session-v1"), never the
   token; it is HttpOnly, SameSite=Strict, Path=/, 30 days (no Secure flag: the server
   speaks plain HTTP; put TLS in front of it for remote use). All compares use
   hmac.compare_digest. Loopback without a token: open, as in V4.
The token is registered with aicorp.redact (masked in every log/event) and a filter on the
uvicorn.access logger scrubs `token=` query values from access-log lines.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import re
import threading
import time
from collections import deque
from collections.abc import Mapping
from http.cookies import CookieError, SimpleCookie

from aicorp.config import Settings
from aicorp.redact import register_secret

TOKEN_ENV = "AICORP_API_TOKEN"
COOKIE_NAME = "aicorp_session"
COOKIE_MAX_AGE_S = 30 * 24 * 3600
_WINDOW_S = 60.0
_MAX_CLIENTS = 10_000
_LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain"})


def resolve_token(settings: Settings) -> str | None:
    """settings.api_token, else $AICORP_API_TOKEN, else None (stripped; empty = None)."""
    tok = (settings.api_token or os.environ.get(TOKEN_ENV) or "").strip()
    return tok or None


def is_loopback(host: str) -> bool:
    h = (host or "").strip().strip("[]").lower()
    if h in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


_QUERY_TOKEN = re.compile(r"([?&]token=)[^&\s\"]*", re.I)


class _ScrubTokenFilter(logging.Filter):
    """Removes ?token=<value> from uvicorn access-log lines (the path is in record.args)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.args and isinstance(record.args, tuple):
            record.args = tuple(_QUERY_TOKEN.sub(r"\1[REDACTED]", a) if isinstance(a, str) else a
                                for a in record.args)
        elif isinstance(record.msg, str):
            record.msg = _QUERY_TOKEN.sub(r"\1[REDACTED]", record.msg)
        return True


def _install_log_filter() -> None:
    lg = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _ScrubTokenFilter) for f in lg.filters):
        lg.addFilter(_ScrubTokenFilter())


class RequestGuard:
    def __init__(self, settings: Settings, *, host: str = "127.0.0.1") -> None:
        self.settings = settings
        self.host = host
        self._token = resolve_token(settings)
        self._session = (hmac.new(self._token.encode(), b"aicorp-session-v1",
                                  hashlib.sha256).hexdigest() if self._token else None)
        self._loopback = is_loopback(host)
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}
        register_secret(self._token)
        register_secret(self._session)
        _install_log_filter()

    # -- helpers --

    @staticmethod
    def _same(given: str | None, expected: str | None) -> bool:
        if not given or not expected:
            return False
        return hmac.compare_digest(given.encode("utf-8", "replace"), expected.encode("utf-8"))

    def _rate_limited(self, client: str) -> bool:
        limit = int(self.settings.api_rate_limit_per_min or 0)
        if limit <= 0:
            return False
        now = time.monotonic()
        with self._lock:
            if len(self._hits) > _MAX_CLIENTS:  # forget idle clients
                for key in [k for k, q in self._hits.items() if not q or now - q[-1] > _WINDOW_S]:
                    del self._hits[key]
            q = self._hits.setdefault(client or "?", deque())
            while q and now - q[0] >= _WINDOW_S:
                q.popleft()
            if len(q) >= limit:
                return True
            q.append(now)
            return False

    @staticmethod
    def _header(headers: Mapping[str, str], name: str) -> str:
        for k, v in headers.items():
            if k.lower() == name:
                return v
        return ""

    def _authenticated(self, headers: Mapping[str, str], query: Mapping[str, str]) -> bool:
        auth = self._header(headers, "authorization")
        scheme, _, value = auth.strip().partition(" ")
        ok = scheme.lower() == "bearer" and self._same(value.strip(), self._token)
        cookie_value = None
        raw = self._header(headers, "cookie")
        if raw:
            try:
                jar = SimpleCookie()
                jar.load(raw)
                if COOKIE_NAME in jar:
                    cookie_value = jar[COOKIE_NAME].value
            except CookieError:
                cookie_value = None
        ok = self._same(cookie_value, self._session) or ok  # evaluate every compare
        ok = self._same(query.get("token"), self._token) or ok
        return ok

    # -- the hook --

    def check(self, method: str, path: str, headers: Mapping[str, str], query: Mapping[str, str],
              client: str) -> tuple[int, str] | None:
        if not self._loopback and self._token is None:
            return 503, (f"refusing to serve on non-loopback host {self.host!r} without an API "
                         f"token: set {TOKEN_ENV} (or bind to 127.0.0.1)")
        if self._rate_limited(client):
            return 429, "too many requests: slow down"
        if self._token is None:
            return None
        if not self._authenticated(headers, query):
            return 401, "authentication required"
        return None

    def login_cookie(self, query: Mapping[str, str]) -> str | None:
        """When ?token=<valid> is present, the Set-Cookie header value to send; else None."""
        if self._token is None or not self._same(query.get("token"), self._token):
            return None
        return (f"{COOKIE_NAME}={self._session}; HttpOnly; SameSite=Strict; Path=/; "
                f"Max-Age={COOKIE_MAX_AGE_S}")
