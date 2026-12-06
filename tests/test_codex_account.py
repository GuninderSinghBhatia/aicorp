"""Codex in the Connect panel, and which seats cloud mode refuses."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from aicorp import account, codex_cli
from aicorp.api import queue_runner
from aicorp.api.app import create_app
from aicorp.config import Settings

SIGNED_OUT = {"installed": True, "signed_in": False, "mode": "",
              "login_command": "codex login", "install_url": codex_cli.INSTALL_URL}


def test_describe_reports_codex_status(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_cli, "status", lambda refresh=False: dict(SIGNED_OUT))
    d = account.describe(settings)
    assert d["codex"]["signed_in"] is False and d["codex"]["login_command"] == "codex login"
    assert d["codex"]["needed"] is False
    settings.role_models["default"] = "chatgpt:gpt-x"
    assert account.describe(settings)["codex"]["needed"] is True
    # A warning, not a block: text seats on ChatGPT still run without Codex.
    assert "Codex" not in account.missing_connections(settings)


def test_codex_refresh_route_forgets_status(settings: Settings,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    forgot: list[bool] = []
    monkeypatch.setattr(codex_cli, "forget_status", lambda: forgot.append(True))
    monkeypatch.setattr(codex_cli, "status", lambda refresh=False: dict(SIGNED_OUT))
    app = create_app(settings, fake=True, demo="todo", poll_interval_s=0.02)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        r = client.post("/api/account/codex/refresh", json={})
        assert r.status_code == 200 and r.json()["codex"]["signed_in"] is False
    assert forgot == [True]


@pytest.mark.parametrize(("model", "refused"), [("openai:gpt-x", False),
                                                ("anthropic:claude-sonnet-5-5", False),
                                                ("chatgpt:gpt-x", True),
                                                ("claude-plan:claude-sonnet-5-5", True)])
def test_cloud_allows_api_key_builders_and_refuses_plan_ones(settings: Settings, model: str,
                                                             refused: bool) -> None:
    settings.role_models["default"] = model
    assert bool(queue_runner.plan_models(settings)) is refused


def test_cli_codex_env_has_no_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-" + "x" * 30)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-" + "x" * 30)
    env: dict[str, Any] = codex_cli.cli_env()
    assert "OPENAI_API_KEY" not in env and "ANTHROPIC_API_KEY" not in env
    assert codex_cli.cli_env("sk-k" + "y" * 30)["CODEX_API_KEY"].startswith("sk-k")
