"""The owner's Claude Console (API) credential: where it comes from and how it is stored.

Anthropic's terms allow products like this one to use API key authentication only: no
Claude.ai (Free/Pro/Max) login, and no collecting or storing of Claude.ai tokens. So the
only credentials handled here are Console API keys and the Anthropic CLI's own login
profile (`ant auth login`, which signs in to a Console organisation through Anthropic's
own flow and which this module never reads, only detects).

Precedence, first match wins:
1. ANTHROPIC_API_KEY in the environment (CI and existing setups behave as before);
2. a key saved through the UI or `aicorp account set-key`: the OS keyring (Windows
   Credential Manager / macOS Keychain / Secret Service), else <home>/secrets/anthropic.key
   readable by the owner only;
3. an `ant auth login` profile, which the Anthropic SDK discovers on its own.

The key itself never goes into the database, an event, a log line, a prompt or a sandbox;
only `sk-ant-…last4` is ever shown.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aicorp.desktop import keyring_service

_log = logging.getLogger(__name__)

KEYRING_USER = "anthropic-api-key"
ENV_VAR = "ANTHROPIC_API_KEY"
# Console keys look like sk-ant-api03-<base64url>; admin keys (sk-ant-admin...) cannot
# call the Messages API and are refused.
_KEY_RE = re.compile(r"^sk-ant-api\d{2}-[A-Za-z0-9_\-]{20,}$")


class CredentialError(ValueError):
    """A key that cannot be used (wrong shape, admin key, nowhere to store it)."""


@dataclass(frozen=True)
class CredentialStatus:
    connected: bool
    method: str  # "env" | "keyring" | "file" | "profile" | "none"
    hint: str  # "sk-ant-…AbCd" or "" (never the key)

    def as_dict(self) -> dict[str, Any]:
        return {"connected": self.connected, "method": self.method, "hint": self.hint}


def mask(key: str) -> str:
    key = key.strip()
    return f"sk-ant-…{key[-4:]}" if len(key) >= 12 else "sk-ant-…"


def validate_key(key: str) -> str:
    key = (key or "").strip()
    if key.startswith("sk-ant-admin"):
        raise CredentialError("that is an Admin API key; it cannot run models. "
                              "Create a regular API key in the Claude Console.")
    if not _KEY_RE.match(key):
        raise CredentialError("that does not look like a Claude Console API key "
                              "(it should start with sk-ant-api).")
    return key


def _secret_file(home: Path, name: str = "anthropic.key") -> Path:
    return Path(home) / "secrets" / name


def _keyring() -> Any | None:
    """The keyring module when a real (secure) backend is available, else None."""
    try:
        import keyring
        from keyring.backends import fail

        backend = keyring.get_keyring()
        if isinstance(backend, fail.Keyring) or getattr(backend, "priority", 0) <= 0:
            return None
        return keyring
    except Exception:  # noqa: BLE001 - no keyring means "use the file fallback"
        return None


def _read_keyring(user: str = KEYRING_USER) -> str | None:
    kr = _keyring()
    if kr is None:
        return None
    try:
        return kr.get_password(keyring_service(), user) or None
    except Exception:  # noqa: BLE001
        _log.warning("could not read the keyring (%s)", "error")
        return None


def _read_file(home: Path, name: str = "anthropic.key") -> str | None:
    try:
        text = _secret_file(home, name).read_text(encoding="utf-8").strip()
        return text or None
    except OSError:
        return None


def has_cli_profile() -> bool:
    """True when the Anthropic SDK would find credentials on its own (an `ant auth login`
    profile, ANTHROPIC_PROFILE or workload identity federation). Detection only."""
    try:
        from anthropic.lib.credentials._constants import _has_auto_discoverable_credentials

        return bool(_has_auto_discoverable_credentials())
    except Exception:  # noqa: BLE001 - an SDK without profile support: no profile
        return False


def stored_key(home: Path) -> tuple[str, str] | None:
    """(key, method) of a key saved by the owner (keyring first, then the file)."""
    if key := _read_keyring():
        return key, "keyring"
    if key := _read_file(home):
        return key, "file"
    return None


def resolve_api_key(home: Path) -> tuple[str | None, str]:
    """(api key or None, method). None with method "profile" means: let the Anthropic SDK
    discover the `ant` login itself; None with "none" means not connected."""
    if key := os.environ.get(ENV_VAR, "").strip():
        return key, "env"
    if found := stored_key(home):
        return found
    if has_cli_profile():
        return None, "profile"
    return None, "none"


def status(home: Path) -> CredentialStatus:
    key, method = resolve_api_key(home)
    return CredentialStatus(connected=method != "none", method=method,
                            hint=mask(key) if key else "")


def save_key(home: Path, key: str) -> str:
    """Validate and store the key (keyring, else owner-only file). Returns the method."""
    return _store(home, validate_key(key), KEYRING_USER, "anthropic.key")


def _store(home: Path, key: str, user: str, name: str) -> str:
    """Store an already validated key under `user` in the keyring, else in the owner-only
    file <home>/secrets/<name>. Returns "keyring" or "file"."""
    kr = _keyring()
    if kr is not None:
        try:
            kr.set_password(keyring_service(), user, key)
            _remove_file(home, name)  # one place only
            return "keyring"
        except Exception:  # noqa: BLE001 - fall through to the file
            _log.warning("keyring refused the key; using the owner-only file instead")
    path = _secret_file(home, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(key)
    return "file"


def _remove_file(home: Path, name: str = "anthropic.key") -> None:
    try:
        _secret_file(home, name).unlink()
    except OSError:
        pass


def clear_key(home: Path) -> bool:
    """Forget the saved key (keyring and file). The env var and an `ant` profile are the
    owner's own and are left alone. True when something was removed."""
    return _forget(home, KEYRING_USER, "anthropic.key")


def _forget(home: Path, user: str, name: str) -> bool:
    removed = False
    kr = _keyring()
    if kr is not None:
        try:
            if kr.get_password(keyring_service(), user):
                kr.delete_password(keyring_service(), user)
                removed = True
        except Exception:  # noqa: BLE001
            pass
    if _secret_file(home, name).exists():
        _remove_file(home, name)
        removed = True
    return removed


def anthropic_client(home: Path, **kwargs: Any) -> Any:
    """An official Anthropic SDK client with the resolved credential (profile discovery
    when no key is set). Raises CredentialError when not connected."""
    import anthropic

    key, method = resolve_api_key(home)
    if method == "none":
        raise CredentialError("no Claude Console credential: connect your account first")
    if key:
        kwargs["api_key"] = key
    return anthropic.Anthropic(**kwargs)
