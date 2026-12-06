"""The owner's OpenAI API key, stored like the Claude Console key (aicorp/credentials.py).

Precedence, first match wins: OPENAI_API_KEY in the environment; a key saved through the
Connect panel or `aicorp account set-key --provider openai` (OS keyring, else
<home>/secrets/openai.key readable by the owner only). The key never goes into the
database, an event, a log line, a prompt or argv; only `sk-…last4` is ever shown. It is
handed to a Codex builder only through that one process's environment.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from aicorp import credentials
from aicorp.credentials import CredentialError, CredentialStatus

ENV_VAR = "OPENAI_API_KEY"
KEYRING_USER = "openai-api-key"
FILE_NAME = "openai.key"
# Project, service-account and legacy keys: sk-proj-..., sk-svcacct-..., sk-...
_KEY_RE = re.compile(r"^sk-[A-Za-z0-9_\-]{20,}$")


def mask(key: str) -> str:
    key = key.strip()
    return f"sk-…{key[-4:]}" if len(key) >= 12 else "sk-…"


def validate_key(key: str) -> str:
    key = (key or "").strip()
    if key.startswith("sk-ant-"):
        raise CredentialError("that is an Anthropic (Claude) key: paste it in the Claude "
                              "card instead, or use an OpenAI API key here.")
    if not _KEY_RE.match(key):
        raise CredentialError("that does not look like an OpenAI API key "
                              "(it should start with sk-).")
    return key


def stored_key(home: Path) -> tuple[str, str] | None:
    if key := credentials._read_keyring(KEYRING_USER):
        return key, "keyring"
    if key := credentials._read_file(home, FILE_NAME):
        return key, "file"
    return None


def resolve_api_key(home: Path) -> tuple[str | None, str]:
    """(api key or None, method): "env" | "keyring" | "file" | "none"."""
    if key := os.environ.get(ENV_VAR, "").strip():
        return key, "env"
    if found := stored_key(home):
        return found
    return None, "none"


def status(home: Path) -> CredentialStatus:
    key, method = resolve_api_key(home)
    return CredentialStatus(connected=key is not None, method=method,
                            hint=mask(key) if key else "")


def save_key(home: Path, key: str) -> str:
    """Validate and store the key. Returns "keyring" or "file"."""
    return credentials._store(home, validate_key(key), KEYRING_USER, FILE_NAME)


def clear_key(home: Path) -> bool:
    """Forget the saved key (the env var is the owner's own and is left alone)."""
    return credentials._forget(home, KEYRING_USER, FILE_NAME)
