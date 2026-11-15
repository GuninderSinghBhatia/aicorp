"""SqliteStore: every method, the event each mutation emits (or not), errors,
cross-connection / cross-process visibility and transactional atomicity."""

from __future__ import annotations

import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from aicorp.bus.contracts import EventLog, Store
from aicorp.bus.store import SqliteStore
from aicorp.errors import NotFound
from aicorp.models.budget import LedgerEntry
from aicorp.models.events import Event, EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec, OrgProposal, RoleProposal
from aicorp.models.run import Artifact, Run


@pytest.fixture
def store(tmp_path: Path) -> Iterator[SqliteStore]:
    s = SqliteStore(tmp_path / "aicorp.db")
    yield s
    s.close()


@pytest.fixture
def run(store: SqliteStore) -> Run:
    return store.create_run(Run(goal="build a todo app", company_budget_usd=2.5))


def _agent(run_id: str, name: str = "builder", **kw: Any) -> AgentSpec:
    fields: dict[str, Any] = dict(run_id=run_id, name=name, role=name, team="eng",
                                  parent_id=None, reports_to="owner", system_prompt="be good",
                                  tools=["send_memo", "write_file"], model="fake:model",
                                  budget_usd=0.25, depth=1)
    fields.update(kw)
    return AgentSpec(**fields)


def _proposal() -> OrgProposal:
    return OrgProposal(
        roles=[RoleProposal(name="builder", role="builder", system_prompt="build",
                            tools=["write_file"], budget_usd=0.5)],
        spec="a todo app", acceptance_criteria=["adds items", "lists items"])


def _events(store: SqliteStore, run_id: str) -> list[Event]:
    return store.events.query(run_id)


def _types(store: SqliteStore, run_id: str) -> list[EventType]:
    return [e.type for e in _events(store, run_id)]


def _last(store: SqliteStore, run_id: str) -> Event:
    return _events(store, run_id)[-1]


def test_satisfies_protocols(store: SqliteStore) -> None:
    s: Store = store
    log: EventLog = store.events
    assert s is store and log is store.events


def test_schema_applies_twice(tmp_path: Path) -> None:
    SqliteStore(tmp_path / "a.db").close()
    s = SqliteStore(tmp_path / "a.db")  # CREATE ... IF NOT EXISTS: reopen is fine
    assert s.list_runs() == []
    s.close()


# ---- runs -------------------------------------------------------------------

def test_create_and_get_run_round_trip(store: SqliteStore, run: Run) -> None:
    got = store.get_run(run.id)
    assert got == run
    assert got.created_at.tzinfo is not None
    e = _last(store, run.id)
    assert e.type == EventType.RUN_STARTED and e.actor_id == "owner"
    assert e.company_id == run.id
    assert e.payload == {"goal": "build a todo app", "budget_usd": 2.5,
                         "template": "code_company"}


def test_get_run_not_found(store: SqliteStore) -> None:
    with pytest.raises(NotFound):
        store.get_run("missing")
    with pytest.raises(NotFound):
        store.is_killed("missing")


def test_list_runs_in_creation_order(store: SqliteStore) -> None:
    a = store.create_run(Run(goal="a", company_budget_usd=1))
    b = store.create_run(Run(goal="b", company_budget_usd=1))
    assert [r.id for r in store.list_runs()] == [a.id, b.id]


def test_set_run_status_non_terminal_emits_nothing(store: SqliteStore, run: Run) -> None:
    before = _types(store, run.id)
    r = store.set_run_status(run.id, "awaiting_approval", actor_id="system")
    assert r.status == "awaiting_approval" and r.finished_at is None
    assert _types(store, run.id) == before


def test_set_run_status_finished(store: SqliteStore, run: Run) -> None:
    r = store.set_run_status(run.id, "finished", actor_id="system", reason="tests pass")
    assert r.status == "finished" and r.finished_at is not None
    e = _last(store, run.id)
    assert e.type == EventType.RUN_FINISHED and e.actor_id == "system"
    assert e.payload == {"reason": "tests pass"}


@pytest.mark.parametrize("status", ["failed", "halted"])
def test_set_run_status_failed_and_halted(store: SqliteStore, run: Run, status: str) -> None:
    r = store.set_run_status(run.id, status, actor_id="system", reason="boom")  # type: ignore[arg-type]
    assert r.status == status and r.finished_at is not None and r.failure_reason == "boom"
    e = _last(store, run.id)
    assert e.type == EventType.RUN_FAILED
    assert e.payload == {"status": status, "reason": "boom"}


def test_set_run_status_keeps_previous_reason(store: SqliteStore, run: Run) -> None:
    store.set_run_status(run.id, "failed", actor_id="system", reason="first")
    assert store.set_run_status(run.id, "halted", actor_id="system").failure_reason == "first"


def test_set_run_status_not_found(store: SqliteStore) -> None:
    with pytest.raises(NotFound):
        store.set_run_status("missing", "running", actor_id="system")


def test_approve_org(store: SqliteStore, run: Run) -> None:
    p = _proposal()
    r = store.approve_org(run.id, p, actor_id="owner")
    assert r.status == "running" and r.approved_proposal == p
    assert store.get_run(run.id).approved_proposal == p
    e = _last(store, run.id)
    assert e.type == EventType.ORG_APPROVED and e.actor_id == "owner"
    assert OrgProposal.model_validate(e.payload) == p


def test_declare_and_clear_done(store: SqliteStore, run: Run) -> None:
    r = store.declare_done(run.id, actor_id="ceo1", summary="all built")
    assert r.done_declared is True
    e = _last(store, run.id)
    assert e.type == EventType.RUN_DONE_DECLARED and e.payload == {"summary": "all built"}
    n = len(_events(store, run.id))
    assert store.clear_done(run.id).done_declared is False
    assert len(_events(store, run.id)) == n  # no event


def test_increment_tester_attempts(store: SqliteStore, run: Run) -> None:
    n = len(_events(store, run.id))
    assert store.increment_tester_attempts(run.id) == 1
    assert store.increment_tester_attempts(run.id) == 2
    assert store.get_run(run.id).tester_attempts == 2
    assert len(_events(store, run.id)) == n
    with pytest.raises(NotFound):
        store.increment_tester_attempts("missing")


def test_set_killed_is_idempotent(store: SqliteStore, run: Run) -> None:
    assert store.is_killed(run.id) is False
    store.set_killed(run.id, actor_id="owner", reason="stop")
    store.set_killed(run.id, actor_id="owner", reason="again")
    assert store.is_killed(run.id) is True
    kills = store.events.query(run.id, types=[EventType.KILLSWITCH_ENGAGED])
    assert len(kills) == 1 and kills[0].payload == {"reason": "stop"}
    with pytest.raises(NotFound):
        store.set_killed("missing", actor_id="owner", reason="x")


def test_kill_visible_across_connections(tmp_path: Path) -> None:
    db = tmp_path / "shared.db"
    a, b = SqliteStore(db), SqliteStore(db)
    try:
        r = a.create_run(Run(goal="g", company_budget_usd=1))
        assert b.is_killed(r.id) is False
        b.set_killed(r.id, actor_id="owner", reason="from b")
        assert a.is_killed(r.id) is True
        assert a.get_run(r.id).killed is True
    finally:
        a.close()
        b.close()


def test_kill_from_another_process(tmp_path: Path) -> None:
    db = tmp_path / "shared.db"
    store = SqliteStore(db)
    try:
        r = store.create_run(Run(goal="g", company_budget_usd=1))
        assert store.is_killed(r.id) is False
        code = (
            "import sys\n"
            "from aicorp.bus.store import SqliteStore\n"
            "s = SqliteStore(sys.argv[1])\n"
            "s.set_killed(sys.argv[2], actor_id='owner', reason='cli')\n"
            "s.close()\n"
        )
        subprocess.run([sys.executable, "-c", code, str(db), r.id], check=True, timeout=60)
        assert store.is_killed(r.id) is True
        assert _types(store, r.id)[-1] == EventType.KILLSWITCH_ENGAGED
    finally:
        store.close()


# ---- agents -----------------------------------------------------------------

def test_add_and_get_agent_round_trip(store: SqliteStore, run: Run) -> None:
    spec = _agent(run.id, can_hire=True, max_children=3, protected=True)
    got = store.add_agent(spec, actor_id="system")
    assert got == spec
    assert store.get_agent(spec.id) == spec
    assert store.get_agent_by_name(run.id, "builder") == spec
    assert store.get_agent_by_name(run.id, "nobody") is None
    e = _last(store, run.id)
    assert e.type == EventType.AGENT_HIRED and e.actor_id == "system" and e.target_id == spec.id
    assert e.payload == {"name": "builder", "role": "builder", "team": "eng", "parent_id": None,
                         "reports_to": "owner", "tools": ["send_memo", "write_file"],
                         "model": "fake:model", "budget_usd": 0.25, "depth": 1,
                         "protected": True}


def test_duplicate_agent_name_raises_value_error(store: SqliteStore, run: Run) -> None:
    store.add_agent(_agent(run.id), actor_id="system")
    n = len(_events(store, run.id))
    with pytest.raises(ValueError):
        store.add_agent(_agent(run.id), actor_id="system")
    assert len(_events(store, run.id)) == n
    other = store.create_run(Run(goal="other", company_budget_usd=1))
    store.add_agent(_agent(other.id), actor_id="system")  # same name, other run: fine


def test_get_agent_not_found(store: SqliteStore) -> None:
    with pytest.raises(NotFound):
        store.get_agent("missing")


def test_list_agents_creation_order_and_status_filter(store: SqliteStore, run: Run) -> None:
    ids = [store.add_agent(_agent(run.id, n), actor_id="system").id for n in ("c", "a", "b")]
    assert [a.id for a in store.list_agents(run.id)] == ids
    store.set_agent_status(ids[1], "idle", actor_id="system")
    assert [a.id for a in store.list_agents(run.id, status="active")] == [ids[0], ids[2]]
    assert [a.id for a in store.list_agents(run.id, status="idle")] == [ids[1]]
    assert store.list_agents("other") == []


@pytest.mark.parametrize(("status", "etype"), [("idle", EventType.AGENT_IDLE),
                                               ("retired", EventType.AGENT_RETIRED)])
def test_set_agent_status_emits(store: SqliteStore, run: Run, status: str,
                                etype: EventType) -> None:
    a = store.add_agent(_agent(run.id), actor_id="system")
    got = store.set_agent_status(a.id, status, actor_id="ceo", reason="done")  # type: ignore[arg-type]
    assert got.status == status
    e = _last(store, run.id)
    assert e.type == etype and e.actor_id == "ceo" and e.target_id == a.id
    assert e.payload == {"reason": "done"}


def test_set_agent_status_active_emits_reactivated_only_from_idle(
        store: SqliteStore, run: Run) -> None:
    a = store.add_agent(_agent(run.id), actor_id="system")
    n = len(_events(store, run.id))
    store.set_agent_status(a.id, "active", actor_id="system")  # active -> active: nothing
    assert len(_events(store, run.id)) == n
    store.set_agent_status(a.id, "idle", actor_id="system")
    n = len(_events(store, run.id))
    assert store.set_agent_status(a.id, "active", actor_id="system").status == "active"
    new = _events(store, run.id)[n:]
    assert [e.type for e in new] == [EventType.AGENT_REACTIVATED]
    with pytest.raises(NotFound):
        store.set_agent_status("missing", "idle", actor_id="system")


def test_touch_agent(store: SqliteStore, run: Run) -> None:
    spec = _agent(run.id)
    a = store.add_agent(spec.model_copy(update={
        "last_active_at": spec.last_active_at.replace(year=2020)}), actor_id="system")
    n = len(_events(store, run.id))
    store.touch_agent(a.id)
    assert store.get_agent(a.id).last_active_at > a.last_active_at
    assert len(_events(store, run.id)) == n
    with pytest.raises(NotFound):
        store.touch_agent("missing")


# ---- memos ------------------------------------------------------------------

def _memo(run_id: str, to_id: str, subject: str = "s", **kw: Any) -> Memo:
    return Memo(run_id=run_id, kind="task", from_id="owner", to_id=to_id, subject=subject,
                body="do it", **kw)


def test_send_memo_round_trip_and_event(store: SqliteStore, run: Run) -> None:
    a = store.add_agent(_agent(run.id), actor_id="system")
    m = _memo(run.id, a.id, artifact_refs=["src/app.py"], requires_response=True)
    assert store.send_memo(m) == m
    assert store.list_memos(run.id) == [m]
    e = _last(store, run.id)
    assert e.type == EventType.MEMO_SENT and e.actor_id == "owner" and e.target_id == a.id
    assert e.payload == {"memo_id": m.id, "kind": "task", "subject": "s", "body": "do it",
                         "artifact_refs": ["src/app.py"], "thread_id": m.thread_id,
                         "requires_response": True}


def test_unread_and_mark_read(store: SqliteStore, run: Run) -> None:
    a = store.add_agent(_agent(run.id), actor_id="system")
    m1 = store.send_memo(_memo(run.id, a.id, "first"))
    m2 = store.send_memo(_memo(run.id, a.id, "second"))
    assert [m.id for m in store.unread_memos(a.id)] == [m1.id, m2.id]
    read = store.mark_read(m1.id, reader_id=a.id)
    assert read.read_at is not None
    e = _last(store, run.id)
    assert e.type == EventType.MEMO_READ and e.actor_id == a.id and e.target_id == m1.id
    n = len(_events(store, run.id))
    again = store.mark_read(m1.id, reader_id=a.id)  # no-op, no event
    assert again.read_at == read.read_at
    assert len(_events(store, run.id)) == n
    assert [m.id for m in store.unread_memos(a.id)] == [m2.id]
    assert store.unread_memos("nobody") == []
    with pytest.raises(NotFound):
        store.mark_read("missing", reader_id=a.id)


def test_unread_memos_oldest_first_by_created_at(store: SqliteStore, run: Run) -> None:
    a = store.add_agent(_agent(run.id), actor_id="system")
    newer = _memo(run.id, a.id, "newer")
    older = _memo(run.id, a.id, "older", created_at=newer.created_at.replace(year=2020))
    store.send_memo(newer)
    store.send_memo(older)
    assert [m.subject for m in store.unread_memos(a.id)] == ["older", "newer"]


def test_agents_with_unread(store: SqliteStore, run: Run) -> None:
    a = store.add_agent(_agent(run.id, "a"), actor_id="system")
    b = store.add_agent(_agent(run.id, "b"), actor_id="system")
    c = store.add_agent(_agent(run.id, "c"), actor_id="system")
    store.send_memo(_memo(run.id, c.id))
    store.send_memo(_memo(run.id, a.id))
    m = store.send_memo(_memo(run.id, b.id))
    assert store.agents_with_unread(run.id) == [a.id, b.id, c.id]  # creation order
    store.mark_read(m.id, reader_id=b.id)
    store.set_agent_status(c.id, "idle", actor_id="system")  # only ACTIVE agents count
    assert store.agents_with_unread(run.id) == [a.id]


# ---- ledger -----------------------------------------------------------------

def test_ledger_and_spend(store: SqliteStore, run: Run) -> None:
    a = store.add_agent(_agent(run.id, "a"), actor_id="system")
    b = store.add_agent(_agent(run.id, "b"), actor_id="system")
    entry = LedgerEntry(run_id=run.id, agent_id=b.id, model="fake:model", tokens_in=100,
                        tokens_out=50, usd=0.25)
    assert store.add_ledger_entry(entry) == entry
    e = _last(store, run.id)
    assert e.type == EventType.BUDGET_CHARGED and e.actor_id == b.id
    assert (e.tokens_in, e.tokens_out, e.cost_usd) == (100, 50, 0.25)
    assert e.payload["model"] == "fake:model" and e.payload["usd"] == 0.25
    store.add_ledger_entry(LedgerEntry(run_id=run.id, agent_id=a.id, model="m", tokens_in=1,
                                       tokens_out=1, usd=0.5))
    store.add_ledger_entry(LedgerEntry(run_id=run.id, agent_id=b.id, model="m", tokens_in=1,
                                       tokens_out=1, usd=0.125))
    assert store.agent_spent(b.id) == pytest.approx(0.375)
    assert store.agent_spent("nobody") == 0.0
    assert store.run_spent(run.id) == pytest.approx(0.875)
    assert store.run_spent("other") == 0.0
    assert store.spend_by_agent(run.id) == {b.id: pytest.approx(0.375), a.id: pytest.approx(0.5)}
    assert store.spend_by_agent("other") == {}


# ---- artifacts --------------------------------------------------------------

def test_artifacts(store: SqliteStore, run: Run) -> None:
    art = Artifact(run_id=run.id, path="src/app.py", sha256="ab" * 32, author_id="a1")
    assert store.record_artifact(art) == art
    assert store.get_artifact(art.id) == art
    assert store.list_artifacts(run.id) == [art]
    assert store.list_artifacts("other") == []
    e = _last(store, run.id)
    assert e.type == EventType.ARTIFACT_WRITTEN and e.actor_id == "a1"
    assert e.payload == {"artifact_id": art.id, "path": "src/app.py", "sha256": "ab" * 32}
    with pytest.raises(NotFound):
        store.get_artifact("missing")


# ---- transactions and threads ----------------------------------------------

def test_row_change_rolls_back_when_event_fails(store: SqliteStore, run: Run,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> Event:
        raise RuntimeError("event write failed")

    monkeypatch.setattr(store.events, "emit", boom)
    with pytest.raises(RuntimeError):
        store.declare_done(run.id, actor_id="ceo", summary="x")
    with pytest.raises(RuntimeError):
        store.add_agent(_agent(run.id), actor_id="system")
    monkeypatch.undo()
    assert store.get_run(run.id).done_declared is False
    assert store.list_agents(run.id) == []
    store.declare_done(run.id, actor_id="ceo", summary="x")  # store still usable
    assert store.get_run(run.id).done_declared is True


def test_parallel_store_mutations(store: SqliteStore, run: Run) -> None:
    agents = [store.add_agent(_agent(run.id, f"w{i}"), actor_id="system") for i in range(6)]

    def work(a: AgentSpec) -> None:
        for _ in range(20):
            store.add_ledger_entry(LedgerEntry(run_id=run.id, agent_id=a.id, model="m",
                                               tokens_in=1, tokens_out=1, usd=0.01))
            store.send_memo(_memo(run.id, a.id))
            store.touch_agent(a.id)
            store.increment_tester_attempts(run.id)

    threads = [threading.Thread(target=work, args=(a,)) for a in agents]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert store.run_spent(run.id) == pytest.approx(6 * 20 * 0.01)
    assert len(store.list_memos(run.id)) == 120
    assert store.get_run(run.id).tester_attempts == 120
    seqs = [e.seq for e in _events(store, run.id)]
    assert len(seqs) == len(set(seqs)) == 1 + 6 + 240
