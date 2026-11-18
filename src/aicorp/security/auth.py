"""API auth and rate limiting (V5). FROZEN signature (Phase 0); S2 implements.

api/app.py's middleware calls RequestGuard.check for every request after the V4 Host /
Origin checks. Return None to allow or (status_code, detail). S2 implements:
settings.api_token bearer auth (Authorization: Bearer, or an HttpOnly same-site cookie the
server sets when the owner opens /?token=<t> once, so the browser UI and EventSource need
no code change); token required when serving on a non-loopback host; constant-time compare;
settings.api_rate_limit_per_min per client (429). Never log or echo the token.
"""

from __future__ import annotations

from collections.abc import Mapping

from aicorp.config import Settings


class RequestGuard:
    def __init__(self, settings: Settings, *, host: str = "127.0.0.1") -> None:
        self.settings = settings
        self.host = host

    def check(self, method: str, path: str, headers: Mapping[str, str], query: Mapping[str, str],
              client: str) -> tuple[int, str] | None:
        return None

    def login_cookie(self, query: Mapping[str, str]) -> str | None:
        """When ?token=<valid> is present, the Set-Cookie header value to send; else None."""
        return None
