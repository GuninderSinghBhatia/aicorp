"""PostgresStore (V5 S1): the SQLite store / event log contract tests re-run against
Postgres, plus Postgres-only checks (append-only triggers, hash chain and tampering,
migrations, cross-connection and cross-process visibility).

Needs a real Postgres: set AICORP_TEST_DATABASE_URL (e.g.
postgresql://aicorp:aicorp@127.0.0.1:55432/aicorp_test). Skipped when unset. Every test
gets a fresh schema (dropped afterwards), selected through the URL's search_path option,
so tests never see each other's rows and identity columns start at 1.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

import tests.test_bus_event_log as event_log_tests
import tests.test_bus_store as store_tests
from aicorp.bus.hashchain import GENESIS, chain_hash, verify
from aicorp.bus.migrations import applied_versions, apply_migrations, load_migrations
from aicorp.models.events import EventType
from aicorp.models.run import Run

DB_URL = os.environ.get("AICORP_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not DB_URL, reason="AICORP_TEST_DATABASE_URL is not set")


# ---- per-test schema --------------------------------------------------------------------


def _with_search_path(url: str, schema: str) -> str:
    option = "options=" + quote(f"-csearch_path={schema}", safe="")
    return url + ("&" if "?" in url else "?") + option


@contextmanager
def fresh_schema_url(base_url: str | None = None) -> Iterator[str]:
    """A URL whose connections live in a brand-new schema; the schema is dropped (with
    everything in it) on exit."""
    import psycopg

    base = base_url or DB_URL
    assert base
    schema = f"aicorp_t_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA "{schema}"')
    try:
        yield _with_search_path(base, schema)
    finally:
        with psycopg.connect(base, autocommit=True) as admin:
            admin.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture
def pg_url() -> Iterator[str]:
    with fresh_schema_url() as url:
        yield url


@pytest.fixture
def store(pg_url: str) -> Iterator[Any]:
    from aicorp.bus.store_pg import PostgresStore

    s = PostgresStore(pg_url)
    yield s
    s.close()


@pytest.fixture
def run(store: Any) -> Run:
    return store.create_run(Run(goal="build a todo app", company_budget_usd=2.5))


# ---- the SQLite contract tests, collected here against the Postgres `store` -------------
# Every test_* function of tests/test_bus_store.py and tests/test_bus_event_log.py that
# only uses the `store` / `run` fixtures runs here unchanged. The ones that open a SQLite
# file directly have Postgres versions below.

_SQLITE_ONLY = {
    "test_schema_applies_twice",
    "test_kill_visible_across_connections",
    "test_kill_from_another_process",
    "test_events_are_append_only",
    "test_concurrent_appends_from_two_connections",
}


def _import_contract_tests(module: Any, prefix: str) -> None:
    for name in dir(module):
        fn = getattr(module, name)
        if name.startswith("test_") and callable(fn) and name not in _SQLITE_ONLY:
            globals()[f"test_{prefix}_{name[len('test_'):]}"] = fn


_import_contract_tests(store_tests, "store")
_import_contract_tests(event_log_tests, "log")


def test_contract_tests_were_imported() -> None:
    names = [n for n in globals() if n.startswith(("test_store_", "test_log_"))]
    assert len(names) >= 30
    assert "test_store_parallel_store_mutations" in names
    assert "test_log_concurrent_appends_no_lost_or_duplicate_seq" in names


# ---- Postgres versions of the SQLite-file tests -----------------------------------------


def test_satisfies_store_protocol(store: Any) -> None:
    from aicorp.bus.contracts import EventLog, Store

    s: Store = store
    log: EventLog = store.events
    assert s is store and log is store.events


def test_open_store_selects_postgres(pg_url: str, tmp_path: Path) -> None:
    from aicorp.bus.factory import open_store
    from aicorp.bus.store_pg import PostgresStore
    from aicorp.config import Settings

    s = open_store(Settings(home=tmp_path / "home", database_url=pg_url))
    try:
        assert isinstance(s, PostgresStore)
        assert pg_url not in repr(s) and "aicorp" not in repr(s.db)
    finally:
        s.close()
    assert not (tmp_path / "home" / "aicorp.sqlite").exists()


def test_reopen_applies_no_migration_twice(pg_url: str) -> None:
    from aicorp.bus.store_pg import PostgresStore

    a = PostgresStore(pg_url)
    r = a.create_run(Run(goal="g", company_budget_usd=1))
    a.close()
    b = PostgresStore(pg_url)
    try:
        assert [x.id for x in b.list_runs()] == [r.id]
        with b.db.connection() as conn:
            assert applied_versions(conn) == [m.version for m in load_migrations()]
            assert apply_migrations(conn) == []
    finally:
        b.close()


def test_kill_visible_across_connections(pg_url: str) -> None:
    from aicorp.bus.store_pg import PostgresStore

    a, b = PostgresStore(pg_url), PostgresStore(pg_url)
    try:
        r = a.create_run(Run(goal="g", company_budget_usd=1))
        assert b.is_killed(r.id) is False
        b.set_killed(r.id, actor_id="owner", reason="from b")
        assert a.is_killed(r.id) is True
        assert a.get_run(r.id).killed is True
        a.set_killed(r.id, actor_id="owner", reason="again from a")  # idempotent
        kills = a.events.query(r.id, types=[EventType.KILLSWITCH_ENGAGED])
        assert [k.payload for k in kills] == [{"reason": "from b"}]
    finally:
        a.close()
        b.close()


def test_kill_from_another_process(store: Any, pg_url: str) -> None:
    r = store.create_run(Run(goal="g", company_budget_usd=1))
    assert store.is_killed(r.id) is False
    code = (
        "import sys\n"
        "from aicorp.bus.store_pg import PostgresStore\n"
        "s = PostgresStore(sys.argv[1])\n"
        "s.set_killed(sys.argv[2], actor_id='owner', reason='cli')\n"
        "s.close()\n"
    )
    subprocess.run([sys.executable, "-c", code, pg_url, r.id], check=True, timeout=60)
    assert store.is_killed(r.id) is True
    assert store.events.query(r.id)[-1].type == EventType.KILLSWITCH_ENGAGED


def test_concurrent_kills_emit_once(pg_url: str) -> None:
    from aicorp.bus.store_pg import PostgresStore

    stores = [PostgresStore(pg_url) for _ in range(3)]
    try:
        r = stores[0].create_run(Run(goal="g", company_budget_usd=1))
        threads = [threading.Thread(target=s.set_killed, args=(r.id,),
                                    kwargs={"actor_id": "owner", "reason": f"k{i}"})
                   for i, s in enumerate(stores * 3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(stores[0].events.query(r.id, types=[EventType.KILLSWITCH_ENGAGED])) == 1
    finally:
        for s in stores:
            s.close()


def test_concurrent_appends_from_two_connections(pg_url: str) -> None:
    from aicorp.bus.store_pg import PostgresStore

    a, b = PostgresStore(pg_url), PostgresStore(pg_url)
    try:
        def work(s: Any) -> None:
            for _ in range(40):
                s.events.emit("r1", EventType.LLM_CALL, "a")

        threads = [threading.Thread(target=work, args=(s,)) for s in (a, b, a, b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        seqs = [e.seq for e in a.events.query("r1")]
        assert seqs == list(range(1, 161))
        assert [e.seq for e in b.events.query("r1")] == seqs
        # Concurrent appends from two pools to one run never fork the chain.
        assert verify(a.events.query("r1"), b.events.hashes("r1")) == (True, None, "ok")
    finally:
        a.close()
        b.close()


def test_duplicate_agent_name_race_is_a_value_error(store: Any, run: Run) -> None:
    errors: list[BaseException] = []

    def hire() -> None:
        try:
            store.add_agent(store_tests._agent(run.id, "same"), actor_id="system")
        except BaseException as exc:  # noqa: BLE001 - collected for the assert
            errors.append(exc)

    threads = [threading.Thread(target=hire) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(store.list_agents(run.id)) == 1
    assert len(errors) == 5 and all(isinstance(e, ValueError) for e in errors)
    assert len(store.events.query(run.id, types=[EventType.AGENT_HIRED])) == 1


def test_templates_and_eval_results(store: Any, run: Run) -> None:
    from aicorp.models.evals import EvalResult

    store.save_template("t1", "a: 1\n", run_id=run.id, actor_id="owner")
    store.save_template("t1", "a: 2\n", run_id=run.id, actor_id="owner")  # replace
    store.save_template("t0", "b: 1\n", run_id=run.id, actor_id="owner")
    assert store.get_template("t1") == "a: 2\n" and store.get_template("nope") is None
    listed = store.list_templates()
    assert [t["name"] for t in listed] == ["t0", "t1"]
    assert all(isinstance(t["created_at"], str) and t["source_run_id"] == run.id
               for t in listed)
    saved = store.events.query(run.id, types=[EventType.TEMPLATE_SAVED])
    assert [e.payload for e in saved] == [{"name": "t1"}, {"name": "t1"}, {"name": "t0"}]

    r1 = EvalResult(eval_run_id="e1", task="todo", passed=True, hidden_exit=0,
                    status="finished", usd=0.01, tokens_in=5)
    r2 = EvalResult(eval_run_id="e2", task="todo", passed=False, status="error")
    n = len(store.events.query(run.id))
    assert store.record_eval_result(r1) == r1
    store.record_eval_result(r2)
    assert store.list_eval_results() == [r1, r2]
    assert store.list_eval_results("e2") == [r2]
    assert len(store.events.query(run.id)) == n  # eval bookkeeping: no event


def test_org_and_budget_mutations_emit(store: Any, run: Run) -> None:
    mgr = store.add_agent(store_tests._agent(run.id, "mgr"), actor_id="system")
    rep = store.add_agent(store_tests._agent(run.id, "rep", parent_id=mgr.id), actor_id="system")
    assert [a.id for a in store.children_of(mgr.id)] == [rep.id]
    store.set_agent_budget(rep.id, 0.5, actor_id="hr", reason="raise")
    assert store.get_agent(rep.id).budget_usd == 0.5
    with pytest.raises(ValueError):
        store.set_agent_budget(rep.id, -1, actor_id="hr", reason="x")
    moved = store.set_agent_parent(rep.id, None, reports_to="owner", actor_id="hr",
                                   reason="manager retired", new_depth=1)
    assert moved.parent_id is None and moved.reports_to == "owner"
    assert store.children_of(mgr.id) == []
    store.set_agent_status(mgr.id, "retired", actor_id="hr")
    assert store.children_of(mgr.id, include_retired=True) == []
    assert store.set_hiring_frozen(run.id, True, actor_id="hr", reason="over") is True
    assert store.set_hiring_frozen(run.id, True, actor_id="hr", reason="over") is False
    assert store.get_run(run.id).hiring_frozen is True
    store.set_run_template(run.id, "content_studio", actor_id="ceo", reason="videos")
    store.set_run_superstep(run.id, 7)
    store.touch_agent(rep.id, superstep=7)
    assert store.get_run(run.id).template == "content_studio"
    assert store.get_run(run.id).superstep == 7
    assert store.get_agent(rep.id).last_active_superstep == 7
    types = [e.type for e in store.events.query(run.id)]
    assert types[-5:] == [EventType.BUDGET_ALLOCATED, EventType.AGENT_REPARENTED,
                          EventType.AGENT_RETIRED, EventType.FREEZE_ON,
                          EventType.ORG_TEMPLATE_SELECTED]
    reparented = store.events.query(run.id, types=[EventType.AGENT_REPARENTED])[0]
    assert reparented.payload == {"name": "rep", "old_parent_id": mgr.id,
                                  "new_parent_id": None, "reports_to": "owner",
                                  "reason": "manager retired", "new_depth": 1}
    for missing in (lambda: store.set_run_superstep("nope", 1),
                    lambda: store.set_hiring_frozen("nope", True, actor_id="a", reason="r"),
                    lambda: store.set_agent_budget("nope", 1, actor_id="a", reason="r")):
        with pytest.raises(Exception, match="nope"):
            missing()


# ---- append-only, enforced by the database ----------------------------------------------


def test_events_are_append_only(store: Any) -> None:
    import psycopg

    store.events.emit("r1", EventType.LLM_CALL, "a")
    with store.db.pool.connection() as conn:
        for sql in ("UPDATE events SET actor_id = 'evil'", "DELETE FROM events",
                    "TRUNCATE events"):
            with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                conn.execute(sql)
    assert store.events.query("r1")[0].actor_id == "a"


# ---- the hash chain ---------------------------------------------------------------------


def test_events_are_chained_per_run_and_verify(store: Any) -> None:
    for i in range(3):
        store.events.emit("R1", EventType.MEMO_SENT, "a", payload={"i": i, "x": 1.5,
                                                                  "s": "é\u0000\n"})
        store.events.emit("R2", EventType.TOOL_CALL, "b", payload={"i": i, "n": [1, 2.0]})
    for run_id in ("R1", "R2"):
        events = store.events.query(run_id)
        hashes = store.events.hashes(run_id)
        assert [h[0] for h in hashes] == [e.seq for e in events]
        assert hashes[0][1] == GENESIS
        assert all(hashes[i][1] == hashes[i - 1][2] for i in range(1, len(hashes)))
        assert hashes[0][2] == chain_hash(GENESIS, events[0])
        assert verify(events, hashes) == (True, None, "ok")


def test_parallel_writers_keep_one_chain_per_run(store: Any) -> None:
    def work(i: int) -> None:
        for j in range(25):
            store.events.emit(f"R{i % 2}", EventType.LLM_CALL, f"a{i}", payload={"j": j})

    threads = [threading.Thread(target=work, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for run_id in ("R0", "R1"):
        events = store.events.query(run_id)
        assert len(events) == 75
        assert verify(events, store.events.hashes(run_id)) == (True, None, "ok")


def _superuser_sql(store: Any, *statements: str) -> None:
    """What an attacker with superuser SQL access does: bypass the triggers."""
    with store.db.pool.connection() as conn, conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")  # triggers off
        for sql in statements:
            conn.execute(sql)


def test_tampering_with_a_row_breaks_the_chain(store: Any) -> None:
    for i in range(4):
        store.events.emit("R1", EventType.MEMO_SENT, "a", payload={"i": i})
    seq2 = store.events.query("R1")[1].seq
    _superuser_sql(store, f"UPDATE events SET payload_json = '{{\"i\": 99}}' WHERE seq = {seq2}")
    ok, bad, why = verify(store.events.query("R1"), store.events.hashes("R1"))
    assert not ok and bad == seq2 and "content" in why


def test_rewriting_a_row_and_its_hash_breaks_the_next_link(store: Any) -> None:
    for i in range(3):
        store.events.emit("R1", EventType.MEMO_SENT, "a", payload={"i": i})
    first, second, _ = store.events.query("R1")
    forged = chain_hash(GENESIS, first.model_copy(update={"actor_id": "evil"}))
    _superuser_sql(store, f"UPDATE events SET actor_id = 'evil', hash = '{forged}' "
                          f"WHERE seq = {first.seq}")
    ok, bad, why = verify(store.events.query("R1"), store.events.hashes("R1"))
    assert not ok and bad == second.seq and "prev_hash" in why


def test_deleting_a_row_breaks_the_chain(store: Any) -> None:
    for i in range(3):
        store.events.emit("R1", EventType.MEMO_SENT, "a", payload={"i": i})
    _, middle, last = store.events.query("R1")
    _superuser_sql(store, f"DELETE FROM events WHERE seq = {middle.seq}")
    ok, bad, why = verify(store.events.query("R1"), store.events.hashes("R1"))
    assert not ok and bad == last.seq and "prev_hash" in why


# ---- migrations -------------------------------------------------------------------------


def test_migration_files_are_numbered_and_recorded(store: Any) -> None:
    migrations = load_migrations()
    assert [m.version for m in migrations] == list(range(1, len(migrations) + 1))
    with store.db.connection() as conn:
        rows = conn.execute("SELECT version, name FROM schema_migrations "
                            "ORDER BY version").fetchall()
    assert [(r["version"], r["name"]) for r in rows] == [(m.version, m.name) for m in migrations]


def test_runner_applies_only_new_migrations(pg_url: str, tmp_path: Path) -> None:
    import psycopg
    from psycopg.rows import dict_row

    (tmp_path / "0001_first.sql").write_text("CREATE TABLE m1 (x INT);", encoding="utf-8")
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        assert apply_migrations(conn, load_migrations(tmp_path)) == [1]
        assert apply_migrations(conn, load_migrations(tmp_path)) == []
        (tmp_path / "0002_second.sql").write_text(
            "CREATE TABLE m2 (y INT); INSERT INTO m2 VALUES (1);", encoding="utf-8")
        assert apply_migrations(conn, load_migrations(tmp_path)) == [2]
        assert conn.execute("SELECT y FROM m2").fetchone() == {"y": 1}
        # A failing migration rolls back completely and is not recorded.
        (tmp_path / "0003_broken.sql").write_text(
            "CREATE TABLE m3 (z INT); SELECT * FROM no_such_table;", encoding="utf-8")
        with pytest.raises(psycopg.errors.UndefinedTable):
            apply_migrations(conn, load_migrations(tmp_path))
        assert applied_versions(conn) == [1, 2]
        assert conn.execute("SELECT to_regclass('m3') AS t").fetchone() == {"t": None}


@pytest.mark.parametrize("name", ["1_short.sql", "0001-dash.sql", "0001_Upper.sql"])
def test_bad_migration_file_names_are_rejected(tmp_path: Path, name: str) -> None:
    (tmp_path / name).write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(ValueError):
        load_migrations(tmp_path)


def test_concurrent_opens_migrate_once(pg_url: str) -> None:
    from aicorp.bus.store_pg import PostgresStore

    opened: list[Any] = []
    errors: list[BaseException] = []

    def open_one() -> None:
        try:
            opened.append(PostgresStore(pg_url))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=open_one) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    try:
        assert errors == []
        with opened[0].db.connection() as conn:
            assert applied_versions(conn) == [m.version for m in load_migrations()]
    finally:
        for s in opened:
            s.close()


# ---- a transaction that fails leaves nothing behind -------------------------------------


def test_failed_event_insert_rolls_back_row_change(store: Any, run: Run,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """The event insert itself fails in the database (not a Python stub): the row change
    in the same transaction must disappear too."""
    real: Callable[..., Any] = store.events.append

    def broken_append(event: Any) -> Any:
        return real(event.model_copy(update={"id": store.events.query(run.id)[0].id}))

    monkeypatch.setattr(store.events, "append", broken_append)
    import psycopg

    with pytest.raises(psycopg.errors.UniqueViolation):
        store.declare_done(run.id, actor_id="ceo", summary="x")
    monkeypatch.undo()
    assert store.get_run(run.id).done_declared is False
    store.declare_done(run.id, actor_id="ceo", summary="x")  # pool connection still usable
    assert store.get_run(run.id).done_declared is True
