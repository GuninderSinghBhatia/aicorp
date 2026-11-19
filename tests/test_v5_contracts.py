"""V5 Phase 0: the hook points every V5 stream fills in are really on the call paths."""

from __future__ import annotations

import pytest

from aicorp.cli import build_parser
from aicorp.config import Settings
from aicorp.models.events import EventType
from tests.test_tools import Company


@pytest.fixture
def co(settings: Settings) -> Company:
    return Company(settings)


def test_policy_hook_can_deny_a_tool(co: Company, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def deny(ctx, tool, args):  # noqa: ANN001, ANN202
        seen.append(tool)
        return "needs the owner's approval"

    monkeypatch.setattr("aicorp.security.policy.check_tool_use", deny)
    res = co.call("builder", "write_file", {"path": "a.py", "content": "x"})
    assert seen == ["write_file"] and not res.ok
    assert co.events(EventType.TOOL_DENIED)[-1].payload["reason"] == "needs the owner's approval"
    assert not (co.ws.root / "a.py").exists()


def test_v5_event_types_exist() -> None:
    for name in ("llm.fallback", "security.flagged", "tool.approval_requested",
                 "alert.raised", "run.resumed"):
        assert EventType(name)


@pytest.mark.parametrize("argv", [["audit", "r1"], ["metrics"], ["metrics", "r1", "--json"],
                                  ["resume", "r1", "--fake"]])
def test_v5_cli_commands_parse(argv: list[str]) -> None:
    assert build_parser().parse_args(argv).command == argv[0]


def test_default_store_is_sqlite(settings: Settings) -> None:
    from aicorp.bus.factory import open_store
    from aicorp.bus.store import SqliteStore

    store = open_store(settings)
    try:
        assert isinstance(store, SqliteStore)
    finally:
        store.close()


def test_bad_database_url_rejected(settings: Settings) -> None:
    from aicorp.bus.factory import open_store

    settings.database_url = "mysql://x"
    with pytest.raises(ValueError):
        open_store(settings)
