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


VENV_LINE = (
    "To install packages, create a virtual environment in the project folder "
    "(`python -m venv .venv`) and use it."
)


def test_shell_env_requires_virtualenv_in_desktop_mode() -> None:
    from aicorp.tools.shell import shell_env

    env = shell_env({"PATH": "x", "AICORP_DESKTOP": "1"})
    assert env["PIP_REQUIRE_VIRTUALENV"] == "1"
    assert "AICORP_DESKTOP" not in env


def test_shell_env_unchanged_outside_desktop() -> None:
    from aicorp.tools.shell import shell_env

    assert "PIP_REQUIRE_VIRTUALENV" not in shell_env({"PATH": "x"})


def test_prompt_has_venv_line_only_in_desktop(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    from aicorp.roles.prompts import build_turn_messages
    from tests.test_tools import Company

    co = Company(settings)
    run = co.store.get_run(co.run.id)
    roster = co.store.list_agents(co.run.id)

    def system_text(agent) -> str:
        return build_turn_messages(agent, run, [], [], 0.5, roster)[0].content

    monkeypatch.delenv("AICORP_DESKTOP", raising=False)
    assert VENV_LINE not in system_text(co.agent("builder"))
    monkeypatch.setenv("AICORP_DESKTOP", "1")
    assert VENV_LINE in system_text(co.agent("builder"))
    assert VENV_LINE not in system_text(co.agent("planner"))  # no shell tools


def test_python_dash_m_aicorp_runs_the_cli() -> None:
    """The desktop launcher starts the server as `python -m aicorp serve` (no aicorp.exe)."""
    import subprocess
    import sys

    r = subprocess.run([sys.executable, "-m", "aicorp", "--help"], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert "serve" in r.stdout


def test_desktop_seats_default_to_claude_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # The Connect panel offers only Claude plan models, so a fresh desktop install must not
    # quietly run its seats on Console API models (which need a funded API key).
    for var in ("AICORP_MODEL_STRONG", "AICORP_MODEL_CHEAP"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AICORP_HOME", str(tmp_path))
    monkeypatch.setenv("AICORP_DESKTOP", "1")
    s = Settings.from_env()
    assert s.role_models == {
        "ceo": "claude-plan:claude-opus-5-5",
        "tester": "claude-plan:claude-opus-5-5",
        "default": "claude-plan:claude-haiku-5-5",
    }


def test_desktop_saved_model_choices_still_win(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from aicorp.config import save_model_choices

    for var in ("AICORP_MODEL_STRONG", "AICORP_MODEL_CHEAP"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AICORP_HOME", str(tmp_path))
    monkeypatch.setenv("AICORP_DESKTOP", "1")
    save_model_choices(tmp_path, {"role_models": {"ceo": "chatgpt:gpt-5.5"}})
    s = Settings.from_env()
    assert s.role_models["ceo"] == "chatgpt:gpt-5.5"
    assert s.role_models["default"] == "claude-plan:claude-haiku-5-5"


def test_dev_seats_keep_api_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    for var in ("AICORP_MODEL_STRONG", "AICORP_MODEL_CHEAP", "AICORP_DESKTOP"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AICORP_HOME", str(tmp_path))
    assert Settings.from_env().role_models["default"] == "anthropic:claude-haiku-5-5"
