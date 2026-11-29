"""Sign in with ChatGPT: let the corp's agents use the owner's ChatGPT plan.

OpenAI's documented flow for open-source and locally run apps
(developers.openai.com/siwc/token-sharing-open-source): an OpenID Connect sign-in with
PKCE in the owner's own browser, a loopback callback on 127.0.0.1, dynamic client
registration (no client secret), an ID-token check, and an access token that is accepted
by the Responses API at https://api.openai.com/v1 for eligible requests counted against the
plan's limits. AI Corp never sees the owner's password.

Credentials live in <home>/secrets/chatgpt.json (owner-only); the access token is
refreshed before it expires, and the rotating refresh token is replaced with it. Tokens
never go into the database, an event, a log or the browser.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

_log = logging.getLogger(__name__)

ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = f"{ISSUER}/api/accounts/authorize"
TOKEN_URL = f"{ISSUER}/api/accounts/oauth/token"
DISCOVERY_URL = f"{ISSUER}/.well-known/openid-configuration"
REVOKE_URL = f"{ISSUER}/oauth/revoke"  # fallback; the discovery document's value wins
RESOURCE = "https://api.openai.com/v1"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"
AGENT_NAME = "AI Corporation"
CALLBACK_PATH = "/auth/callback"
REFRESH_MARGIN_S = 120  # refresh this long before the access token expires
PENDING_TTL_S = 900  # an unfinished sign-in attempt is forgotten after 15 minutes


class ChatGPTError(Exception):
    """A sign-in or token problem, with a message fit to show the owner."""


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _write_private(path: Path, data: dict[str, Any]) -> None:
    """Atomic write, readable by the owner only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


def check_redirect(uri: str) -> str:
    """The callback must be http://127.0.0.1:<port>/auth/callback (only the port varies)."""
    parts = urlsplit(uri)
    if (parts.scheme != "http" or parts.hostname != "127.0.0.1" or not parts.port
            or parts.path != CALLBACK_PATH or parts.query or parts.fragment):
        raise ChatGPTError(
            "ChatGPT sign-in needs the office at http://127.0.0.1:<port>/ (open it by that "
            "address, not localhost or another host)")
    return uri


class ChatGPTAuth:
    """One host's ChatGPT connection. Thread-safe; refreshes are serialized."""

    def __init__(self, home: Path | str, *, http: httpx.Client | None = None,
                 signing_key_for: Callable[[str], Any] | None = None,
                 now: Callable[[], float] = time.time) -> None:
        self.home = Path(home)
        self.http = http or httpx.Client(timeout=30)
        self._signing_key_for = signing_key_for or self._jwks_key
        self.now = now
        self._lock = threading.Lock()
        self._pending: dict[str, dict[str, Any]] = {}
        self._discovery: dict[str, Any] | None = None

    # ---- files

    @property
    def cred_path(self) -> Path:
        return self.home / "secrets" / "chatgpt.json"

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.cred_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def host_id(self) -> str:
        """This host's stable, opaque ext_agent_host_id (chosen before the first sign-in)."""
        path = self.home / "secrets" / "chatgpt-host.json"
        try:
            hid = json.loads(path.read_text(encoding="utf-8")).get("ext_agent_host_id")
            if isinstance(hid, str) and hid.startswith("urn:uuid:"):
                return hid
        except (OSError, ValueError):
            pass
        hid = f"urn:uuid:{uuid.uuid4()}"
        _write_private(path, {"ext_agent_host_id": hid})
        return hid

    # ---- discovery and keys

    def _discover(self) -> dict[str, Any]:
        if self._discovery is None:
            try:
                r = self.http.get(DISCOVERY_URL)
                self._discovery = r.json() if r.status_code == 200 else {}
            except (httpx.HTTPError, ValueError):
                self._discovery = {}
        return self._discovery

    def _jwks_key(self, token: str) -> Any:
        import jwt

        uri = self._discover().get("jwks_uri")
        if not uri:
            raise ChatGPTError("could not load OpenAI's signing keys")
        keys = jwt.PyJWKSet.from_dict(self.http.get(uri).json())
        kid = jwt.get_unverified_header(token).get("kid")
        for k in keys.keys:
            if k.key_id == kid:
                return k.key
        raise ChatGPTError("OpenAI's ID token was signed with an unknown key")

    # ---- sign-in

    def start(self, redirect_uri: str) -> str:
        """A fresh authorization URL for the owner's browser (state, nonce and PKCE are
        kept for the callback). First sign-in registers this app; later ones reuse the
        issued client and hint the account."""
        check_redirect(redirect_uri)
        verifier = _b64url(secrets.token_bytes(48))
        state = _b64url(secrets.token_bytes(24))
        nonce = _b64url(secrets.token_bytes(24))
        saved = self._load()
        client_id = saved.get("client_id") or "dynamic_agent_client"
        params = {
            "client_id": client_id,
            "ext_agent_host_id": self.host_id(),
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": SCOPES,
            "resource": RESOURCE,
            "state": state,
            "nonce": nonce,
            "code_challenge_method": "S256",
            "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
        }
        if client_id == "dynamic_agent_client":
            params["agent_name_hint"] = AGENT_NAME
        else:
            if saved.get("id_token"):
                params["id_token_hint"] = saved["id_token"]
            if saved.get("email"):
                params["login_hint"] = saved["email"]
        with self._lock:
            cutoff = self.now() - PENDING_TTL_S
            self._pending = {k: v for k, v in self._pending.items() if v["at"] > cutoff}
            self._pending[state] = {"verifier": verifier, "nonce": nonce, "at": self.now(),
                                    "redirect_uri": redirect_uri, "client_id": client_id}
        return f"{AUTHORIZE_URL}?{urlencode(params)}"

    def finish(self, params: dict[str, str]) -> dict[str, Any]:
        """Handle the loopback callback: validate state, exchange the code, check the ID
        token and the plan permission, save. Returns status()."""
        with self._lock:
            pending = self._pending.pop(params.get("state") or "", None)
        if pending is None:
            raise ChatGPTError("this sign-in link is stale or was not started here (state "
                               "mismatch): start again from the office")
        if params.get("error"):
            if params["error"] == "access_denied":
                raise ChatGPTError("you declined the ChatGPT sign-in")
            raise ChatGPTError(f"ChatGPT sign-in failed ({params['error']})")
        client_id = pending["client_id"]
        if client_id == "dynamic_agent_client":
            client_id = params.get("client_id") or ""
            if not client_id or client_id == "dynamic_agent_client":
                raise ChatGPTError("ChatGPT did not issue a client for this app: registration "
                                   "is incomplete, start again")
        elif params.get("client_id") and params["client_id"] != client_id:
            raise ChatGPTError("ChatGPT answered for a different app registration")
        code = params.get("code")
        if not code:
            raise ChatGPTError("ChatGPT returned no authorization code")
        tokens = self._token_request({
            "grant_type": "authorization_code", "client_id": client_id, "code": code,
            "code_verifier": pending["verifier"], "redirect_uri": pending["redirect_uri"],
            "resource": RESOURCE,
        })
        claims = self._verify_id_token(tokens.get("id_token", ""), client_id, pending["nonce"])
        scopes = sorted(str(tokens.get("scope", "")).split())
        if PLAN_SCOPE not in scopes:
            raise ChatGPTError("ChatGPT plan use was not allowed for this app: sign in again "
                               "and allow \"Use your ChatGPT plan\"")
        saved = self._load()
        if saved.get("subject") and saved.get("client_id") == client_id and saved["subject"] != claims["sub"]:
            raise ChatGPTError("that is a different ChatGPT account than this registration")
        record = {
            "email": claims.get("email", ""), "issuer": ISSUER, "subject": claims["sub"],
            "client_id": client_id, "ext_agent_host_id": self.host_id(),
            "id_token": tokens.get("id_token", ""), "access_token": tokens["access_token"],
            "refresh_token": tokens.get("refresh_token", ""), "token_type": "Bearer",
            "expires_in": int(tokens.get("expires_in", 3600)), "scopes": scopes,
            "saved_at": self.now(),
        }
        with self._lock:
            _write_private(self.cred_path, record)
        _log.info("ChatGPT connected (plan usage granted)")
        return self.status()

    def _token_request(self, form: dict[str, str]) -> dict[str, Any]:
        try:
            r = self.http.post(TOKEN_URL, data=form)
        except httpx.HTTPError as exc:
            raise ChatGPTError(f"could not reach ChatGPT ({type(exc).__name__})") from None
        if r.status_code != 200:
            try:
                err = r.json().get("error", r.status_code)
            except ValueError:
                err = r.status_code
            raise ChatGPTError(f"ChatGPT refused the token request ({err})")
        data = r.json()
        if not data.get("access_token"):
            raise ChatGPTError("ChatGPT returned no access token")
        return data

    def _verify_id_token(self, token: str, client_id: str, nonce: str) -> dict[str, Any]:
        import jwt

        if not token:
            raise ChatGPTError("ChatGPT returned no ID token")
        try:
            claims = jwt.decode(token, self._signing_key_for(token), algorithms=["RS256"],
                                audience=client_id, issuer=ISSUER,
                                options={"require": ["exp", "iss", "aud", "sub"]})
        except ChatGPTError:
            raise
        except jwt.PyJWTError as exc:
            raise ChatGPTError(f"ChatGPT's ID token did not check out ({type(exc).__name__})") from None
        if claims.get("nonce") != nonce:
            raise ChatGPTError("ChatGPT's ID token did not match this sign-in (nonce)")
        return claims

    # ---- using and ending the connection

    def status(self) -> dict[str, Any]:
        saved = self._load()
        connected = bool(saved.get("access_token")) and PLAN_SCOPE in saved.get("scopes", [])
        return {"connected": connected, "email": saved.get("email", "") if connected else "",
                "plan": connected, "registered": bool(saved.get("client_id"))}

    def access_token(self) -> str:
        """A valid access token, refreshed (serialized) when it is near expiry."""
        with self._lock:
            saved = self._load()
            if not saved.get("access_token"):
                raise ChatGPTError("ChatGPT is not connected: sign in from the office")
            expires = float(saved.get("saved_at", 0)) + float(saved.get("expires_in", 0))
            if self.now() < expires - REFRESH_MARGIN_S:
                return saved["access_token"]
            if not saved.get("refresh_token"):
                self._clear(saved)
                raise ChatGPTError("the ChatGPT session ended: sign in again from the office")
            try:
                tokens = self._token_request({
                    "grant_type": "refresh_token", "client_id": saved["client_id"],
                    "refresh_token": saved["refresh_token"], "resource": RESOURCE,
                })
            except ChatGPTError:
                self._clear(saved)
                raise ChatGPTError("the ChatGPT session could not be renewed: sign in again "
                                   "from the office") from None
            saved.update({
                "access_token": tokens["access_token"],
                "refresh_token": tokens.get("refresh_token") or saved["refresh_token"],
                "expires_in": int(tokens.get("expires_in", 3600)),
                "scopes": sorted(str(tokens.get("scope", " ".join(saved.get("scopes", [])))).split()),
                "saved_at": self.now(),
            })
            _write_private(self.cred_path, saved)
            return saved["access_token"]

    def _clear(self, saved: dict[str, Any]) -> None:
        """Forget the tokens; keep the registration (client id, account) for a later sign-in."""
        keep = {k: saved[k] for k in ("email", "issuer", "subject", "client_id",
                                       "ext_agent_host_id", "id_token") if k in saved}
        _write_private(self.cred_path, keep)

    def sign_out(self) -> bool:
        """Revoke the renewable session, then forget the tokens. True when revocation was
        confirmed (False: cleared locally anyway; the owner can disconnect in ChatGPT)."""
        with self._lock:
            saved = self._load()
            confirmed = True
            if saved.get("refresh_token") and saved.get("client_id"):
                url = self._discover().get("revocation_endpoint") or REVOKE_URL
                try:
                    r = self.http.post(url, data={"token": saved["refresh_token"],
                                                  "token_type_hint": "refresh_token",
                                                  "client_id": saved["client_id"]})
                    confirmed = r.status_code == 200
                except httpx.HTTPError:
                    confirmed = False
            self._clear(saved)
        return confirmed

    def models(self) -> list[dict[str, str]]:
        """The signed-in account's models meant for a picker ({slug, display_name})."""
        token = self.access_token()
        try:
            r = self.http.get(f"{RESOURCE}/models", headers={"Authorization": f"Bearer {token}"})
            data = r.json() if r.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            return []
        out = []
        for m in data.get("models", []) if isinstance(data, dict) else []:
            if isinstance(m, dict) and m.get("visibility") == "list" and m.get("slug"):
                out.append({"slug": str(m["slug"]), "display_name": str(m.get("display_name") or m["slug"])})
        return out


_instances: dict[str, ChatGPTAuth] = {}
_instances_lock = threading.Lock()


def auth_for(home: Path | str) -> ChatGPTAuth:
    """One shared ChatGPTAuth per data dir (pending sign-ins and refreshes are in memory)."""
    key = str(Path(home).resolve())
    with _instances_lock:
        if key not in _instances:
            _instances[key] = ChatGPTAuth(home)
        return _instances[key]
