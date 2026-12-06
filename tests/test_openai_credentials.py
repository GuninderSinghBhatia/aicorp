"""The owner's OpenAI API key: stored like the Anthropic one (keyring, else owner-only file),
never shown in full. The keyring is conftest's in-memory one."""

from __future__ import annotations

import json
from typing import Any

import pytest

from aicorp import credentials, openai_credentials
from aicorp.config import Settings

KEY = "sk-proj-" + "a" * 40 + "wxyz"
ANT_KEY = "sk-ant-api03-" + "A" * 80 + "wxyz"


def test_not_connected_by_default(settings: Settings) -> None:
    st = openai_credentials.status(settings.home)
    assert (st.connected, st.method, st.hint) == (False, "none", "")


def test_save_resolve_clear_keyring(settings: Settings) -> None:
    assert openai_credentials.save_key(settings.home, "  " + KEY + "\n") == "keyring"
    assert openai_credentials.resolve_api_key(settings.home) == (KEY, "keyring")
    st = openai_credentials.status(settings.home)
    assert st.connected and st.hint.endswith("wxyz") and KEY not in json.dumps(st.as_dict())
    assert openai_credentials.clear_key(settings.home) is True
    assert openai_credentials.status(settings.home).method == "none"


def test_file_fallback_without_keyring(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "_keyring", lambda: None)
    assert openai_credentials.save_key(settings.home, KEY) == "file"
    assert (settings.home / "secrets" / "openai.key").exists()
    assert openai_credentials.resolve_api_key(settings.home) == (KEY, "file")
    assert openai_credentials.clear_key(settings.home)
    assert not (settings.home / "secrets" / "openai.key").exists()


def test_env_wins(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    openai_credentials.save_key(settings.home, KEY)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-" + "e" * 40)
    assert openai_credentials.resolve_api_key(settings.home) == ("sk-" + "e" * 40, "env")


@pytest.mark.parametrize("bad", ["", "hello", ANT_KEY])
def test_bad_keys_refused(settings: Settings, bad: str) -> None:
    with pytest.raises(credentials.CredentialError) as err:
        openai_credentials.save_key(settings.home, bad)
    if bad == ANT_KEY:
        assert "Anthropic" in str(err.value)
    assert openai_credentials.status(settings.home).method == "none"


def test_anthropic_and_openai_keys_do_not_collide(settings: Settings, _isolated_claude_credentials: Any) -> None:
    credentials.save_key(settings.home, ANT_KEY)
    openai_credentials.save_key(settings.home, KEY)
    assert credentials.resolve_api_key(settings.home) == (ANT_KEY, "keyring")
    assert openai_credentials.resolve_api_key(settings.home) == (KEY, "keyring")
    openai_credentials.clear_key(settings.home)
    assert credentials.resolve_api_key(settings.home) == (ANT_KEY, "keyring")


def test_cli_set_and_clear_openai_key(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                      capsys: pytest.CaptureFixture[str]) -> None:
    import io

    from aicorp.cli import main

    monkeypatch.setenv("AICORP_HOME", str(settings.home))
    monkeypatch.setattr("sys.stdin", io.StringIO(KEY + "\n"))
    assert main(["account", "set-key", "--provider", "openai"]) == 0
    out = capsys.readouterr().out
    assert "Saved" in out and KEY not in out
    assert openai_credentials.resolve_api_key(settings.home) == (KEY, "keyring")
    assert credentials.resolve_api_key(settings.home)[1] == "none"
    assert main(["account", "clear-key", "--provider", "openai"]) == 0
    assert openai_credentials.status(settings.home).method == "none"
