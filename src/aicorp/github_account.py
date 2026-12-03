"""The owner's GitHub connection for project backups (docs/superpowers/specs/
2026-12-03-github-backup-design.md).

The token is stored like the Claude key (credentials.py): the OS keyring (service "aicorp",
user "github-token"), else <home>/secrets/github.token readable by the owner only. It never
goes into the database, an event, a log line, a prompt or a sandbox; only "…last4" is shown.

<home>/github.json holds the rest: {"owner": account or organisation, "enabled": bool}.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from aicorp import credentials
from aicorp.redact import redact

_log = logging.getLogger(__name__)

KEYRING_USER = "github-token"
CONFIG_FILE = "github.json"
API = "https://api.github.com"
# Fine-grained (github_pat_…) and classic (ghp_…) personal access tokens, and OAuth user
# tokens from "Connect GitHub" (gho_…, ghu_… for a GitHub App).
_TOKEN_RE = re.compile(r"^(github_pat_[A-Za-z0-9_]{20,}|gh[pou]_[A-Za-z0-9]{20,})$")
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")


class TokenError(ValueError):
    """A token or owner that cannot be used, with a message fit to show the owner."""


def mask(token: str) -> str:
    return f"…{token[-4:]}" if len(token) >= 8 else "…"


def validate_token(token: str) -> str:
    token = (token or "").strip()
    if not _TOKEN_RE.match(token):
        raise TokenError("that does not look like a GitHub personal access token "
                         "(it should start with github_pat_ or ghp_)")
    return token


def validate_owner(owner: str) -> str:
    owner = (owner or "").strip().lstrip("@")
    if not _OWNER_RE.match(owner):
        raise TokenError("that is not a GitHub account or organisation name")
    return owner


def _secret_file(home: Path) -> Path:
    return Path(home) / "secrets" / "github.token"


def token(home: Path) -> str | None:
    """The saved token (keyring first, then the file), or None."""
    kr = credentials._keyring()
    if kr is not None:
        try:
            if t := kr.get_password(credentials.keyring_service(), KEYRING_USER):
                return t
        except Exception:  # noqa: BLE001
            _log.warning("could not read the keyring for the GitHub token")
    try:
        return _secret_file(home).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _method(home: Path) -> str:
    kr = credentials._keyring()
    if kr is not None:
        try:
            if kr.get_password(credentials.keyring_service(), KEYRING_USER):
                return "keyring"
        except Exception:  # noqa: BLE001
            pass
    return "file" if _secret_file(home).exists() else "none"


def save_token(home: Path, value: str) -> str:
    """Validate and store the token. Returns where it went: "keyring" or "file"."""
    value = validate_token(value)
    kr = credentials._keyring()
    if kr is not None:
        try:
            kr.set_password(credentials.keyring_service(), KEYRING_USER, value)
            _remove_file(home)
            return "keyring"
        except Exception:  # noqa: BLE001
            _log.warning("keyring refused the GitHub token; using the owner-only file")
    path = _secret_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value)
    return "file"


def _remove_file(home: Path) -> None:
    try:
        _secret_file(home).unlink()
    except OSError:
        pass


def clear_token(home: Path) -> bool:
    removed = False
    kr = credentials._keyring()
    if kr is not None:
        try:
            if kr.get_password(credentials.keyring_service(), KEYRING_USER):
                kr.delete_password(credentials.keyring_service(), KEYRING_USER)
                removed = True
        except Exception:  # noqa: BLE001
            pass
    if _secret_file(home).exists():
        _remove_file(home)
        removed = True
    return removed


_CLIENT_ID_RE = re.compile(r"^(Iv1\.|Iv23|Ov23)?[A-Za-z0-9.]{16,40}$")


def load_config(home: Path) -> dict[str, Any]:
    try:
        data = json.loads((Path(home) / CONFIG_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    kind = data.get("owner_kind")
    return {"owner": str(data.get("owner") or ""), "enabled": bool(data.get("enabled", False)),
            "owner_kind": kind if kind in ("user", "org") else "",
            "login": str(data.get("login") or ""),
            "client_id": os.environ.get("AICORP_GITHUB_CLIENT_ID") or str(data.get("client_id") or "")}


def save_config(home: Path, *, owner: str | None = None, enabled: bool | None = None,
                owner_kind: str | None = None, login: str | None = None,
                client_id: str | None = None) -> dict[str, Any]:
    cfg = load_config(home)
    if owner is not None:
        new = validate_owner(owner) if owner.strip() else ""
        if new.lower() != cfg["owner"].lower():
            cfg["owner_kind"] = ""  # re-detected on the next use
        cfg["owner"] = new
    if enabled is not None:
        cfg["enabled"] = bool(enabled)
    if owner_kind is not None:
        cfg["owner_kind"] = owner_kind if owner_kind in ("user", "org") else ""
    if login is not None:
        cfg["login"] = login
    if client_id is not None:
        client_id = client_id.strip()
        if client_id and not _CLIENT_ID_RE.match(client_id):
            raise TokenError("that does not look like a GitHub OAuth app Client ID")
        cfg["client_id"] = client_id
    Path(home).mkdir(parents=True, exist_ok=True)
    stored = {k: v for k, v in cfg.items() if not (k == "client_id" and os.environ.get("AICORP_GITHUB_CLIENT_ID"))}
    (Path(home) / CONFIG_FILE).write_text(json.dumps(stored, indent=2), encoding="utf-8")
    return cfg


def status(home: Path) -> dict[str, Any]:
    t = token(home)
    cfg = load_config(home)
    return {"connected": bool(t and cfg["owner"]), "has_token": bool(t),
            "hint": mask(t) if t else "", "method": _method(home) if t else "none",
            "owner": cfg["owner"], "enabled": cfg["enabled"], "login": cfg["login"],
            "owner_kind": cfg["owner_kind"], "client_id": cfg["client_id"],
            "signing_in": device_status()}


def ready(home: Path) -> tuple[str, str] | None:
    """(token, owner) when GitHub is switched on for projects and fully configured."""
    cfg = load_config(home)
    if not cfg["enabled"] or not cfg["owner"]:
        return None
    t = token(home)
    return (t, cfg["owner"]) if t else None


def connection(home: Path, *, transport: Any = None) -> tuple[str, str, str] | None:
    """(token, owner, "user"|"org") when ready; the kind is detected once and remembered."""
    got = ready(home)
    if got is None:
        return None
    tok, owner = got
    kind = load_config(home)["owner_kind"]
    if not kind:
        from aicorp.repos.github import urllib_transport

        kind = owner_kind(tok, owner, transport or urllib_transport)
        save_config(home, owner_kind=kind)
    return tok, owner, kind


def owner_kind(tok: str, owner: str, transport: Any) -> str:
    """"user" when `owner` is the token's own account, "org" when it is an organisation the
    token can see. Raises TokenError otherwise."""
    headers = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "aicorp-backup"}
    status_code, me = transport("GET", f"{API}/user", headers, None)
    if status_code == 401:
        raise TokenError("GitHub did not accept that token (expired or revoked?)")
    if status_code != 200 or not isinstance(me, dict):
        raise TokenError(f"GitHub answered {status_code} when checking the token")
    if str(me.get("login", "")).lower() == owner.lower():
        return "user"
    status_code, _ = transport("GET", f"{API}/orgs/{owner}", headers, None)
    if status_code == 200:
        return "org"
    raise TokenError(f"{owner!r} is neither your GitHub account ({me.get('login')}) nor an "
                     "organisation this token can see")


def test(home: Path, *, transport: Any = None) -> dict[str, Any]:
    """Check the saved token against GitHub: {ok, user, owner_kind} or {ok: False, error}."""
    from aicorp.repos.github import urllib_transport

    t = token(home)
    owner = load_config(home)["owner"]
    if not t or not owner:
        return {"ok": False, "error": "save a token and an account or organisation name first"}
    tr = transport or urllib_transport
    try:
        kind = owner_kind(t, owner, tr)
    except TokenError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": redact(f"could not reach GitHub: {type(exc).__name__}: {exc}").replace(t, "…")}
    save_config(home, owner_kind=kind)
    return {"ok": True, "owner": owner, "owner_kind": kind}


# ---- "Connect GitHub": GitHub's device sign-in (OAuth device flow) -----------------------
# The owner registers one OAuth app on GitHub (device flow enabled) and gives AI Corp its
# Client ID (not a secret). Connect asks GitHub for a one-time code; the owner enters it on
# github.com/login/device and approves the "repo" permission; a background thread here
# polls GitHub until it hands over the token, which goes straight to the keyring. The
# device code stays on the server; the browser only sees the short user code.

DEVICE_CODE_URL = "https://github.com/login/device/code"
TOKEN_URL = "https://github.com/login/oauth/access_token"
SCOPE = "repo"

_device: dict[str, Any] = {}  # the one sign-in in progress (this process)
_device_lock = threading.Lock()


def device_status() -> dict[str, Any]:
    """{} when idle; else {state, user_code, verification_uri, expires_at, error}."""
    with _device_lock:
        return {k: v for k, v in _device.items() if k != "device_code"}


def _form_headers() -> dict[str, str]:
    return {"Accept": "application/json", "Content-Type": "application/json",
            "User-Agent": "aicorp-backup"}


def device_start(home: Path, *, transport: Any = None, sleep: Any = None,
                 background: bool = True) -> dict[str, Any]:
    """Ask GitHub for a device code and start polling for the token. Returns what the
    owner needs: {state: "waiting", user_code, verification_uri, expires_at}."""
    from aicorp.repos.github import urllib_transport

    client_id = load_config(home)["client_id"]
    if not client_id:
        raise TokenError("add your GitHub OAuth app's Client ID first (Set up the sign-in)")
    tr = transport or urllib_transport
    code, data = tr("POST", DEVICE_CODE_URL, _form_headers(),
                    {"client_id": client_id, "scope": SCOPE})
    if code != 200 or not isinstance(data, dict) or "device_code" not in data:
        msg = data.get("error_description") or data.get("error") if isinstance(data, dict) else ""
        raise TokenError(f"GitHub refused the sign-in request ({code}): {msg or 'check the Client ID, and that Device Flow is enabled for the app'}")
    state = {"state": "waiting", "user_code": str(data.get("user_code", "")),
             "verification_uri": str(data.get("verification_uri") or "https://github.com/login/device"),
             "expires_at": time.time() + int(data.get("expires_in") or 900),
             "interval": max(5, int(data.get("interval") or 5)),
             "device_code": str(data["device_code"]), "error": ""}
    with _device_lock:
        _device.clear()
        _device.update(state)
    if background:
        threading.Thread(target=_device_poll, args=(home, client_id, tr, sleep or time.sleep),
                         daemon=True, name="github-device").start()
    return device_status()


def _device_poll(home: Path, client_id: str, tr: Any, sleep: Any) -> None:
    while True:
        with _device_lock:
            if _device.get("state") != "waiting":
                return
            device_code = _device["device_code"]
            interval = _device["interval"]
            expired = time.time() > _device["expires_at"]
        if expired:
            _device_finish("failed", "the code expired before it was entered; press Connect again")
            return
        sleep(interval)
        try:
            code, data = tr("POST", TOKEN_URL, _form_headers(), {
                "client_id": client_id, "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        except Exception as exc:  # noqa: BLE001 - a network blip: try again next interval
            _log.warning("GitHub device poll failed: %s", type(exc).__name__)
            continue
        data = data if isinstance(data, dict) else {}
        if tok := data.get("access_token"):
            try:
                _connected(home, str(tok), tr)
            except Exception as exc:  # noqa: BLE001
                _device_finish("failed", redact(str(exc)).replace(str(tok), "…")[:300])
                return
            _device_finish("connected", "")
            return
        err = data.get("error", "")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            with _device_lock:
                _device["interval"] = int(data.get("interval") or interval + 5)
            continue
        reason = {"access_denied": "you cancelled the sign-in on GitHub",
                  "expired_token": "the code expired; press Connect again"}.get(
            err, data.get("error_description") or err or f"GitHub answered {code}")
        _device_finish("failed", str(reason))
        return


def _device_finish(state: str, error: str) -> None:
    with _device_lock:
        _device["state"] = state
        _device["error"] = error
        _device.pop("device_code", None)


def _connected(home: Path, tok: str, tr: Any) -> str:
    """Store the token and make the signed-in account the owner. Returns the login."""
    headers = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "aicorp-backup"}
    code, me = tr("GET", f"{API}/user", headers, None)
    if code != 200 or not isinstance(me, dict) or not me.get("login"):
        raise TokenError(f"GitHub did not return the signed-in account ({code})")
    login = str(me["login"])
    save_token(home, tok)
    cfg = load_config(home)
    # Projects go to the signed-in account unless the owner already chose an organisation.
    owner = cfg["owner"] or login
    save_config(home, owner=owner, login=login, enabled=True,
                owner_kind="user" if owner.lower() == login.lower() else "")
    return login


def disconnect(home: Path, *, transport: Any = None) -> dict[str, Any]:
    """Forget the token and switch GitHub off. An OAuth token is also revoked on GitHub
    when the app's client secret is configured (AICORP_GITHUB_CLIENT_SECRET); otherwise the
    owner revokes it at github.com/settings/applications. Returns {revoked: bool}."""
    import base64

    from aicorp.repos.github import urllib_transport

    tok = token(home)
    cfg = load_config(home)
    secret = os.environ.get("AICORP_GITHUB_CLIENT_SECRET", "")
    revoked = False
    if tok and tok.startswith(("gho_", "ghu_")) and cfg["client_id"] and secret:
        basic = base64.b64encode(f"{cfg['client_id']}:{secret}".encode()).decode()
        try:
            code, _ = (transport or urllib_transport)(
                "DELETE", f"{API}/applications/{cfg['client_id']}/grant",
                {"Authorization": f"Basic {basic}", "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", "User-Agent": "aicorp-backup"},
                {"access_token": tok})
            revoked = code == 204
        except Exception:  # noqa: BLE001
            revoked = False
    clear_token(home)
    save_config(home, enabled=False, login="")
    with _device_lock:
        _device.clear()
    return {"revoked": revoked}
