"""Part C 2.14 V1: JSON structured logs to <AICORP_HOME>/aicorp.log, redacted;
WARNING+ briefly to stderr; stdout untouched."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from aicorp import cli
from aicorp.config import Settings
from aicorp.redact import MASK

SECRET = "sk-" + "Zz9Yy8Xx7Ww6Vv5Uu4Tt3Ss2"


def _lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_json_log_lines_are_redacted_and_carry_run_id(tmp_path: Path,
                                                       capsys: pytest.CaptureFixture[str]) -> None:
    settings = Settings(home=tmp_path / "home")
    root = logging.getLogger()
    level = root.level
    handlers = cli.configure_logging(settings)
    try:
        log = logging.getLogger("aicorp.test")
        log.info("starting with key %s", SECRET, extra={"run_id": "run-1"})
        try:
            raise RuntimeError(f"boom {SECRET}")
        except RuntimeError:
            log.exception("crashed", extra={"run_id": "run-1"})
    finally:
        cli._remove_handlers(handlers)
        root.setLevel(level)
    assert not [h for h in handlers if h in root.handlers]

    lines = _lines(settings.home / cli.LOG_FILE_NAME)
    mine = [x for x in lines if x["logger"] == "aicorp.test"]
    assert [x["level"] for x in mine] == ["INFO", "ERROR"]
    assert all(x["run_id"] == "run-1" and "ts" in x for x in mine)
    assert MASK in str(mine[0]["msg"]) and SECRET not in json.dumps(lines)
    assert "Traceback" in str(mine[1]["exc"])

    captured = capsys.readouterr()
    assert captured.out == ""
    err = captured.err.strip().splitlines()
    assert err == ["aicorp error: crashed"]  # brief: WARNING+ only, no traceback


def test_main_sets_up_and_removes_log_handlers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("AICORP_HOME", str(home))
    before = list(logging.getLogger().handlers)
    level = logging.getLogger().level
    assert cli.main(["events", "no-such-run"]) == cli.EXIT_USAGE
    assert (home / cli.LOG_FILE_NAME).exists()
    assert logging.getLogger().handlers == before
    assert logging.getLogger().level == level
    assert capsys.readouterr().out == ""
