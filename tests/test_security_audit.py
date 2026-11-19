"""V5 S2: `aicorp audit <run_id>` verifies a run's hash-chained event log."""

from __future__ import annotations

import sqlite3

import pytest

from aicorp import cli
from aicorp.bus.store import SqliteStore
from aicorp.config import Settings
from aicorp.models.events import EventType
from aicorp.models.run import Run


def _seed(settings: Settings, n: int = 4) -> str:
    settings.ensure_dirs()
    store = SqliteStore(settings.db_path)
    run = store.create_run(Run(goal="g", company_budget_usd=1.0))
    for i in range(n):
        store.events.emit(run.id, EventType.MEMO_SENT, "a", payload={"i": i})
    store.events.emit("other-run", EventType.MEMO_SENT, "a", payload={"i": 0})
    store.close()
    return run.id


def _main(settings: Settings, monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setenv("AICORP_HOME", str(settings.home))
    monkeypatch.delenv("AICORP_DATABASE_URL", raising=False)
    return cli.main(list(argv))


def test_intact_chain_exits_0(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                              capsys: pytest.CaptureFixture[str]) -> None:
    run_id = _seed(settings)
    assert _main(settings, monkeypatch, "audit", run_id) == 0
    out = capsys.readouterr().out
    assert "ok" in out.lower() and run_id in out and "events" in out


def test_tampered_event_exits_1_and_names_the_seq(settings: Settings,
                                                  monkeypatch: pytest.MonkeyPatch,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    run_id = _seed(settings)
    conn = sqlite3.connect(settings.db_path)
    seqs = [r[0] for r in conn.execute("SELECT seq FROM events WHERE run_id = ? ORDER BY seq",
                                       (run_id,))]
    bad = seqs[2]
    conn.execute("DROP TRIGGER IF EXISTS events_no_update")
    conn.execute("UPDATE events SET payload_json = '{\"i\": 99}' WHERE seq = ?", (bad,))
    conn.commit()
    conn.close()
    assert _main(settings, monkeypatch, "audit", run_id) == 1
    out = capsys.readouterr()
    text = out.out + out.err
    assert "FAILED" in text and f"seq {bad}" in text and "content" in text


def test_deleted_event_is_detected(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = _seed(settings)
    conn = sqlite3.connect(settings.db_path)
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
        conn.execute(f"DROP TRIGGER {name}")
    seq = conn.execute("SELECT seq FROM events WHERE run_id = ? ORDER BY seq LIMIT 1 OFFSET 1",
                       (run_id,)).fetchone()[0]
    conn.execute("DELETE FROM events WHERE seq = ?", (seq,))
    conn.commit()
    conn.close()
    assert _main(settings, monkeypatch, "audit", run_id) == 1


def test_unknown_run_is_a_usage_error(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(settings)
    assert _main(settings, monkeypatch, "audit", "no-such-run") == 2
