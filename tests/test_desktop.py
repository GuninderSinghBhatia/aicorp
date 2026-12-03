"""Desktop mode flag and the separate keyring service (desktop.py)."""

from __future__ import annotations

import pytest

from aicorp import desktop, github_account as gh
from aicorp.config import Settings

TOKEN = "github_pat_" + "A" * 70 + "wxyz"


def test_is_desktop_only_when_flag_is_1() -> None:
    assert desktop.is_desktop({}) is False
    assert desktop.is_desktop({"AICORP_DESKTOP": "1"}) is True
    assert desktop.is_desktop({"AICORP_DESKTOP": "true"}) is False


def test_keyring_service_by_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AICORP_DESKTOP", raising=False)
    assert desktop.keyring_service() == "aicorp"
    monkeypatch.setenv("AICORP_DESKTOP", "1")
    assert desktop.keyring_service() == "aicorp-desktop"


def test_github_token_uses_desktop_service(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, _isolated_claude_credentials
) -> None:
    monkeypatch.setenv("AICORP_DESKTOP", "1")
    assert gh.save_token(settings.home, TOKEN) == "keyring"
    services = {service for service, _ in _isolated_claude_credentials.store}
    assert services == {"aicorp-desktop"}
