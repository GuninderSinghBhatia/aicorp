"""Shared fixtures. FROZEN (Phase 0)."""

from __future__ import annotations

from pathlib import Path

import pytest

from aicorp.config import FAKE_MODEL, Settings
from aicorp.models.org import Limits


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Isolated settings: everything under tmp_path, every role on the fake model,
    company cap $1.00 (one fake call costs $0.002)."""
    s = Settings(
        home=tmp_path / "home",
        limits=Limits(company_budget_usd=1.0),
        role_models={"ceo": FAKE_MODEL, "tester": FAKE_MODEL, "default": FAKE_MODEL},
        meeting_triggers=[],  # V3: tests opt in to meetings explicitly
    )
    s.ensure_dirs()
    return s


class _MemoryKeyring:
    """In-memory stand-in for the OS keyring: tests never touch the owner's real
    credential store (Windows Credential Manager, Keychain)."""

    priority = 1

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, user: str) -> str | None:
        return self.store.get((service, user))

    def set_password(self, service: str, user: str, password: str) -> None:
        self.store[(service, user)] = password

    def delete_password(self, service: str, user: str) -> None:
        self.store.pop((service, user), None)


@pytest.fixture(autouse=True)
def _isolated_claude_credentials(monkeypatch: pytest.MonkeyPatch) -> _MemoryKeyring:
    """No test reads the owner's Claude key, keyring or `ant` login profile."""
    from aicorp import credentials

    ring = _MemoryKeyring()
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    # OpenAI keys too (aicorp/openai_credentials.py shares this keyring).
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.setattr(credentials, "_keyring", lambda: ring)
    monkeypatch.setattr(credentials, "has_cli_profile", lambda: False)
    return ring
