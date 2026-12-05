"""Postgres store (V5 stream S1). FROZEN interface: PostgresStore(url) implements
aicorp.bus.contracts.Store exactly like SqliteStore (same semantics, events in the same
transaction as the change they record, append-only events enforced in the database, the
V5 hash chain via bus/hashchain.py), with schema migrations in bus/migrations/.

Concurrency model (agent turns run on parallel threads; `aicorp kill` is another process):
- One psycopg_pool.ConnectionPool per store, connections in autocommit mode, so a read
  outside a transaction always sees the latest committed state (is_killed hits the DB).
- A write transaction is bound to the calling thread (threading.local). Nested
  `transaction()` calls and every read made while it is open use the same connection, so a
  Store mutation and its event commit together and see their own uncommitted rows.
- Appends to one run are serialised with pg_advisory_xact_lock on the run id, held until
  commit: the run's hash chain cannot fork and its seq order equals its commit order
  (so polling a run by seq never skips an event).
- Lock order is always "row locks, then the run's advisory lock" (events are emitted last
  in every method), which keeps concurrent mutations deadlock free.

The database URL is never logged and never kept in a repr (it may hold a password).
"""

from __future__ import annotations

import json
import threading
import time
import weakref
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from aicorp.bus.hashchain import GENESIS, chain_hash
from aicorp.bus.migrations import apply_migrations
from aicorp.bus.sqlite_db import to_iso, to_json
from aicorp.bus.store import (
    _TERMINAL,
    _agent_from_row,
    hired_payload,
    _memo_from_row,
    _run_from_row,
    _status_event,
)
from aicorp.errors import NotFound
from aicorp.models.budget import LedgerEntry
from aicorp.models.evals import EvalResult
from aicorp.models.events import Event, EventType
from aicorp.observability.spans import stamp_span
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec, AgentStatus, OrgProposal
from aicorp.models.persona import Persona
from aicorp.models.run import Artifact, Run, RunStatus

PgConn = psycopg.Connection[DictRow]

_EVENT_COLUMNS = (
    "id, ts, company_id, run_id, type, actor_id, target_id, payload_json, "
    "tokens_in, tokens_out, cost_usd, parent_event_id"
)
_ARTIFACT_COLUMNS = "id, run_id, path, sha256, author_id, created_at"
_EVAL_COLUMNS = (
    "id, eval_run_id, task, run_id, git_commit, passed, hidden_exit, status, usd, tokens_in, "
    "tokens_out, wall_s, agents_hired, memos_sent, tester_retries, created_at"
)


def _utc(dt: datetime | None) -> datetime | None:
    """Aware UTC datetime for a TIMESTAMPTZ parameter (naive values are taken as UTC)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _now() -> datetime:
    return datetime.now(UTC)


def _configure(conn: PgConn) -> None:
    # Timestamps come back in UTC (values are equal either way; this keeps them tidy).
    conn.execute("SET TIME ZONE 'UTC'")


class PgDb:
    """Connection pool + per-thread write transactions, shared by PostgresStore and
    PostgresEventLog (the Postgres counterpart of bus/sqlite_db.SqliteDb)."""

    def __init__(self, url: str, *, min_size: int = 1, max_size: int = 10,
                 timeout: float = 30.0) -> None:
        self._local = threading.local()
        self.pool: ConnectionPool[PgConn] = ConnectionPool(
            url,
            min_size=min_size,
            max_size=max_size,
            timeout=timeout,
            kwargs={"autocommit": True, "row_factory": dict_row},
            configure=_configure,
            check=ConnectionPool.check_connection,
            open=True,
            name="aicorp-store",
        )
        # Close the pool at the latest at interpreter exit: CLI commands may never call
        # close(), and an unclosed pool stalls shutdown waiting for its worker threads.
        self._close = weakref.finalize(self, self.pool.close)
        try:
            with self.pool.connection() as conn:
                apply_migrations(conn)
        except BaseException:
            self._close()
            raise

    def __repr__(self) -> str:  # never show the URL
        return "PgDb(<postgres>)"

    def _current(self) -> PgConn | None:
        return getattr(self._local, "conn", None)

    @contextmanager
    def transaction(self) -> Iterator[PgConn]:
        """Write transaction on this thread. Nested calls join the outer transaction;
        an exception anywhere rolls the whole transaction back."""
        conn = self._current()
        if conn is not None:
            yield conn
            return
        with self.pool.connection() as conn, conn.transaction():
            self._local.conn = conn
            try:
                yield conn
            finally:
                self._local.conn = None

    @contextmanager
    def connection(self) -> Iterator[PgConn]:
        """The thread's open transaction if any (to read its own writes), else a pooled
        autocommit connection."""
        conn = self._current()
        if conn is not None:
            yield conn
            return
        with self.pool.connection() as conn:
            yield conn

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> DictRow | None:
        with self.connection() as conn:
            return conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[DictRow]:
        with self.connection() as conn:
            return conn.execute(sql, params).fetchall()

    def close(self) -> None:
        self._close()  # idempotent


def _row_to_event(row: DictRow) -> Event:
    return Event.model_validate({
        "id": row["id"],
        "seq": row["seq"],
        "ts": row["ts"],
        "company_id": row["company_id"],
        "run_id": row["run_id"],
        "type": row["type"],
        "actor_id": row["actor_id"],
        "target_id": row["target_id"],
        "payload": json.loads(row["payload_json"]),
        "tokens_in": row["tokens_in"],
        "tokens_out": row["tokens_out"],
        "cost_usd": row["cost_usd"],
        "parent_event_id": row["parent_event_id"],
    })


class PostgresEventLog:
    """Implements aicorp.bus.contracts.EventLog on Postgres. append() joins the calling
    thread's open transaction, so Store mutations and their events commit together."""

    def __init__(self, db: PgDb) -> None:
        self._db = db
        self.live: Any = None  # bus/live.py Live, set by build_services

    def append(self, event: Event) -> Event:
        """Persist and return the event with `seq` assigned (any seq passed in is ignored).
        Stores prev_hash / hash chained per run, computed in the insert transaction while
        holding the run's advisory lock."""
        event = stamp_span(event)  # observability: link to the open span, if any
        with self._db.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                         ("aicorp.events:" + event.run_id,))
            row = conn.execute(
                "SELECT hash FROM events WHERE run_id = %s ORDER BY seq DESC LIMIT 1",
                (event.run_id,)).fetchone()
            prev = row["hash"] if row is not None and row["hash"] else GENESIS
            digest = chain_hash(prev, event)
            inserted = conn.execute(
                f"INSERT INTO events ({_EVENT_COLUMNS}, prev_hash, hash) VALUES "
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING seq",
                (
                    event.id, _utc(event.ts), event.company_id, event.run_id, str(event.type),
                    event.actor_id, event.target_id, to_json(event.payload), event.tokens_in,
                    event.tokens_out, event.cost_usd, event.parent_event_id, prev, digest,
                ),
            ).fetchone()
            assert inserted is not None
            stored = event.model_copy(update={"seq": int(inserted["seq"])})
        if self.live is not None:  # cloud stack: wake streams (bus/live.py)
            self.live.publish(stored.run_id, stored.seq or 0)
        return stored

    def hashes(self, run_id: str) -> list[tuple[int, str | None, str | None]]:
        rows = self._db.fetchall(
            "SELECT seq, prev_hash, hash FROM events WHERE run_id = %s ORDER BY seq", (run_id,))
        return [(int(r["seq"]), r["prev_hash"], r["hash"]) for r in rows]

    def emit(
        self,
        run_id: str,
        type: EventType,
        actor_id: str,
        *,
        target_id: str | None = None,
        payload: dict[str, Any] | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: float = 0.0,
        parent_event_id: str | None = None,
    ) -> Event:
        return self.append(Event(
            company_id=run_id, run_id=run_id, type=type, actor_id=actor_id,
            target_id=target_id, payload=payload or {}, tokens_in=tokens_in,
            tokens_out=tokens_out, cost_usd=cost_usd, parent_event_id=parent_event_id,
        ))

    def query(
        self,
        run_id: str | None = None,
        *,
        types: Sequence[EventType] | None = None,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> list[Event]:
        if types is not None and len(types) == 0:
            return []
        where = ["seq > %s"]
        params: list[Any] = [after_seq]
        if run_id is not None:
            where.append("run_id = %s")
            params.append(run_id)
        if types is not None:
            where.append("type = ANY(%s)")
            params.append([str(t) for t in types])
        sql = f"SELECT seq, {_EVENT_COLUMNS} FROM events WHERE {' AND '.join(where)} ORDER BY seq"
        if limit:
            sql += " LIMIT %s"
            params.append(limit)
        return [_row_to_event(r) for r in self._db.fetchall(sql, params)]

    def subscribe(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        poll_interval_s: float = 0.5,
        stop: Callable[[], bool] | None = None,
    ) -> Iterator[Event]:
        """Poll by seq (same contract as SqliteEventLog.subscribe)."""
        last = after_seq
        while True:
            batch = self.query(run_id, after_seq=last)
            for event in batch:
                last = event.seq or last
                yield event
            if stop is not None and stop():
                return
            if not batch:
                time.sleep(poll_interval_s)


class PostgresStore:
    """Implements aicorp.bus.contracts.Store on Postgres. Applies pending migrations
    (bus/migrations/) on open. `self.events` is a PostgresEventLog sharing this pool."""

    def __init__(self, url: str, *, min_size: int = 1, max_size: int = 10) -> None:
        self.db = PgDb(url, min_size=min_size, max_size=max_size)
        self.events = PostgresEventLog(self.db)

    def __repr__(self) -> str:  # never show the URL
        return "PostgresStore(<postgres>)"

    def close(self) -> None:
        self.db.close()

    # ---- runs ---------------------------------------------------------------
    def create_run(self, run: Run) -> Run:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO runs (id, goal, template, company_budget_usd, status, killed, "
                "approved_proposal_json, done_declared, tester_attempts, superstep, "
                "hiring_frozen, failure_reason, created_at, finished_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    run.id, run.goal, run.template, run.company_budget_usd, run.status,
                    run.killed,
                    run.approved_proposal.model_dump_json() if run.approved_proposal else None,
                    run.done_declared, run.tester_attempts, run.superstep, run.hiring_frozen,
                    run.failure_reason, _utc(run.created_at), _utc(run.finished_at),
                ),
            )
            self.events.emit(run.id, EventType.RUN_STARTED, "owner",
                             payload={"goal": run.goal, "budget_usd": run.company_budget_usd,
                                      "template": run.template})
        return self.get_run(run.id)

    def get_run(self, run_id: str) -> Run:
        row = self.db.fetchone("SELECT * FROM runs WHERE id = %s", (run_id,))
        if row is None:
            raise NotFound(f"run {run_id}")
        return _run_from_row(row)

    def _lock_run(self, conn: PgConn, run_id: str) -> DictRow:
        """SELECT ... FOR NO KEY UPDATE inside a transaction. Raises NotFound."""
        row = conn.execute("SELECT * FROM runs WHERE id = %s FOR NO KEY UPDATE",
                           (run_id,)).fetchone()
        if row is None:
            raise NotFound(f"run {run_id}")
        return row

    def _update_run(self, conn: PgConn, run_id: str, **cols: Any) -> None:
        assignments = ", ".join(f"{c} = %s" for c in cols)
        cur = conn.execute(f"UPDATE runs SET {assignments} WHERE id = %s",
                           (*cols.values(), run_id))
        if cur.rowcount == 0:
            raise NotFound(f"run {run_id}")

    def set_run_status(
        self, run_id: str, status: RunStatus, *, actor_id: str, reason: str | None = None
    ) -> Run:
        terminal = status in _TERMINAL
        with self.db.transaction() as conn:
            current = self._lock_run(conn, run_id)
            self._update_run(conn, run_id, status=status,
                             failure_reason=reason or current["failure_reason"],
                             finished_at=_now() if terminal else None)
            if status == "finished":
                self.events.emit(run_id, EventType.RUN_FINISHED, actor_id,
                                 payload={"reason": reason})
            elif status in ("failed", "halted"):
                self.events.emit(run_id, EventType.RUN_FAILED, actor_id,
                                 payload={"status": status, "reason": reason})
        return self.get_run(run_id)

    def approve_org(self, run_id: str, proposal: OrgProposal, *, actor_id: str) -> Run:
        with self.db.transaction() as conn:
            self._update_run(conn, run_id, approved_proposal_json=proposal.model_dump_json(),
                             status="running")
            self.events.emit(run_id, EventType.ORG_APPROVED, actor_id,
                             payload=proposal.model_dump(mode="json"))
        return self.get_run(run_id)

    def declare_done(self, run_id: str, *, actor_id: str, summary: str) -> Run:
        with self.db.transaction() as conn:
            self._update_run(conn, run_id, done_declared=True)
            self.events.emit(run_id, EventType.RUN_DONE_DECLARED, actor_id,
                             payload={"summary": summary})
        return self.get_run(run_id)

    def clear_done(self, run_id: str) -> Run:
        with self.db.transaction() as conn:
            self._update_run(conn, run_id, done_declared=False)
        return self.get_run(run_id)

    def increment_tester_attempts(self, run_id: str) -> int:
        with self.db.transaction() as conn:
            row = conn.execute(
                "UPDATE runs SET tester_attempts = tester_attempts + 1 WHERE id = %s "
                "RETURNING tester_attempts", (run_id,)).fetchone()
            if row is None:
                raise NotFound(f"run {run_id}")
            return int(row["tester_attempts"])

    def set_killed(self, run_id: str, *, actor_id: str, reason: str) -> None:
        with self.db.transaction() as conn:
            # The row lock serialises concurrent kills (any process): only one emits.
            if self._lock_run(conn, run_id)["killed"]:
                return
            self._update_run(conn, run_id, killed=True)
            self.events.emit(run_id, EventType.KILLSWITCH_ENGAGED, actor_id,
                             payload={"reason": reason})

    def is_killed(self, run_id: str) -> bool:
        # Autocommit read: the latest committed state, whichever process wrote it.
        row = self.db.fetchone("SELECT killed FROM runs WHERE id = %s", (run_id,))
        if row is None:
            raise NotFound(f"run {run_id}")
        return bool(row["killed"])

    def list_runs(self) -> list[Run]:
        return [_run_from_row(r) for r in self.db.fetchall("SELECT * FROM runs ORDER BY ord")]

    # ---- agents -------------------------------------------------------------
    def add_agent(self, spec: AgentSpec, *, actor_id: str) -> AgentSpec:
        duplicate = ValueError(f"duplicate agent name {spec.name!r} in run {spec.run_id}")
        try:
            with self.db.transaction() as conn:
                if self.get_agent_by_name(spec.run_id, spec.name) is not None:
                    raise duplicate
                conn.execute(
                    "INSERT INTO agents (id, run_id, name, role, team, parent_id, reports_to, "
                    "system_prompt, tools_json, model, budget_usd, can_hire, max_children, "
                    "depth, protected, status, created_at, last_active_at, "
                    "last_active_superstep, persona_json) VALUES "
                    "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                    "%s)",
                    (
                        spec.id, spec.run_id, spec.name, spec.role, spec.team, spec.parent_id,
                        spec.reports_to, spec.system_prompt, to_json(spec.tools), spec.model,
                        spec.budget_usd, spec.can_hire, spec.max_children, spec.depth,
                        spec.protected, spec.status, _utc(spec.created_at),
                        _utc(spec.last_active_at), spec.last_active_superstep,
                        spec.persona.model_dump_json() if spec.persona else None,
                    ),
                )
                self.events.emit(spec.run_id, EventType.AGENT_HIRED, actor_id,
                                 target_id=spec.id,
                                 payload=hired_payload(spec))
        except psycopg.errors.UniqueViolation as exc:
            # Lost a race with a concurrent hire of the same name (or a duplicate id).
            if "name" in str(exc.diag.constraint_name or ""):
                raise duplicate from exc
            raise
        return self.get_agent(spec.id)

    def get_agent(self, agent_id: str) -> AgentSpec:
        row = self.db.fetchone("SELECT * FROM agents WHERE id = %s", (agent_id,))
        if row is None:
            raise NotFound(f"agent {agent_id}")
        return _agent_from_row(row)

    def get_agent_by_name(self, run_id: str, name: str) -> AgentSpec | None:
        row = self.db.fetchone("SELECT * FROM agents WHERE run_id = %s AND name = %s",
                               (run_id, name))
        return _agent_from_row(row) if row is not None else None

    def list_agents(self, run_id: str, *, status: AgentStatus | None = None) -> list[AgentSpec]:
        if status is None:
            rows = self.db.fetchall("SELECT * FROM agents WHERE run_id = %s ORDER BY ord",
                                    (run_id,))
        else:
            rows = self.db.fetchall(
                "SELECT * FROM agents WHERE run_id = %s AND status = %s ORDER BY ord",
                (run_id, status))
        return [_agent_from_row(r) for r in rows]

    def _lock_agent(self, conn: PgConn, agent_id: str) -> AgentSpec:
        row = conn.execute("SELECT * FROM agents WHERE id = %s FOR NO KEY UPDATE",
                           (agent_id,)).fetchone()
        if row is None:
            raise NotFound(f"agent {agent_id}")
        return _agent_from_row(row)

    def set_agent_status(
        self, agent_id: str, status: AgentStatus, *, actor_id: str, reason: str = ""
    ) -> AgentSpec:
        with self.db.transaction() as conn:
            agent = self._lock_agent(conn, agent_id)
            event_type = _status_event(agent.status, status)
            conn.execute("UPDATE agents SET status = %s WHERE id = %s", (status, agent_id))
            if event_type is not None:
                self.events.emit(agent.run_id, event_type, actor_id, target_id=agent_id,
                                 payload={"reason": reason})
        return self.get_agent(agent_id)

    def touch_agent(self, agent_id: str, superstep: int | None = None) -> None:
        with self.db.transaction() as conn:
            if superstep is None:
                cur = conn.execute("UPDATE agents SET last_active_at = %s WHERE id = %s",
                                   (_now(), agent_id))
            else:
                cur = conn.execute(
                    "UPDATE agents SET last_active_at = %s, last_active_superstep = %s "
                    "WHERE id = %s", (_now(), superstep, agent_id))
            if cur.rowcount == 0:
                raise NotFound(f"agent {agent_id}")

    # ---- V2: org and budgets ------------------------------------------------
    def children_of(self, agent_id: str, *, include_retired: bool = False) -> list[AgentSpec]:
        sql = "SELECT * FROM agents WHERE parent_id = %s"
        if not include_retired:
            sql += " AND status != 'retired'"
        return [_agent_from_row(r) for r in self.db.fetchall(sql + " ORDER BY ord", (agent_id,))]

    def set_agent_persona(
        self, agent_id: str, persona: Persona, *, actor_id: str, reason: str
    ) -> AgentSpec:
        with self.db.transaction() as conn:
            agent = self._lock_agent(conn, agent_id)
            conn.execute("UPDATE agents SET persona_json = %s WHERE id = %s",
                         (persona.model_dump_json(), agent_id))
            self.events.emit(agent.run_id, EventType.PERSONA_UPDATED, actor_id,
                             target_id=agent_id,
                             payload={"name": agent.name,
                                      "persona": persona.model_dump(mode="json"),
                                      "reason": reason})
        return self.get_agent(agent_id)

    def set_agent_tools(
        self, agent_id: str, tools: list[str], *, actor_id: str, reason: str
    ) -> AgentSpec:
        with self.db.transaction() as conn:
            agent = self._lock_agent(conn, agent_id)
            conn.execute("UPDATE agents SET tools_json = %s WHERE id = %s",
                         (to_json(list(tools)), agent_id))
            self.events.emit(agent.run_id, EventType.AGENT_TOOLS_SET, actor_id,
                             target_id=agent_id,
                             payload={"name": agent.name, "tools": list(tools),
                                      "reason": reason})
        return self.get_agent(agent_id)

    def set_agent_budget(
        self, agent_id: str, budget_usd: float, *, actor_id: str, reason: str
    ) -> AgentSpec:
        if budget_usd < 0:
            raise ValueError("budget_usd must be >= 0")
        with self.db.transaction() as conn:
            agent = self._lock_agent(conn, agent_id)
            conn.execute("UPDATE agents SET budget_usd = %s WHERE id = %s",
                         (budget_usd, agent_id))
            self.events.emit(agent.run_id, EventType.BUDGET_ALLOCATED, actor_id,
                             target_id=agent_id,
                             payload={"name": agent.name, "old": agent.budget_usd,
                                      "new": budget_usd, "reason": reason})
        return self.get_agent(agent_id)

    def set_agent_parent(
        self, agent_id: str, parent_id: str | None, *, reports_to: str, actor_id: str,
        reason: str,
        new_depth: int | None = None,
    ) -> AgentSpec:
        with self.db.transaction() as conn:
            agent = self._lock_agent(conn, agent_id)
            conn.execute("UPDATE agents SET parent_id = %s, reports_to = %s WHERE id = %s",
                         (parent_id, reports_to, agent_id))
            payload: dict[str, Any] = {
                "name": agent.name, "old_parent_id": agent.parent_id,
                "new_parent_id": parent_id, "reports_to": reports_to, "reason": reason}
            if new_depth is not None:
                payload["new_depth"] = new_depth
            self.events.emit(agent.run_id, EventType.AGENT_REPARENTED, actor_id,
                             target_id=agent_id, payload=payload)
        return self.get_agent(agent_id)

    def set_run_template(self, run_id: str, template: str, *, actor_id: str, reason: str) -> Run:
        with self.db.transaction() as conn:
            self._update_run(conn, run_id, template=template)
            self.events.emit(run_id, EventType.ORG_TEMPLATE_SELECTED, actor_id,
                             payload={"template": template, "reason": reason})
        return self.get_run(run_id)

    def set_run_superstep(self, run_id: str, superstep: int) -> None:
        with self.db.transaction() as conn:
            self._update_run(conn, run_id, superstep=superstep)

    def set_hiring_frozen(self, run_id: str, frozen: bool, *, actor_id: str, reason: str) -> bool:
        with self.db.transaction() as conn:
            if bool(self._lock_run(conn, run_id)["hiring_frozen"]) == frozen:
                return False
            self._update_run(conn, run_id, hiring_frozen=frozen)
            self.events.emit(run_id, EventType.FREEZE_ON if frozen else EventType.FREEZE_OFF,
                             actor_id, payload={"reason": reason})
        return True

    # ---- V2: templates and evals --------------------------------------------
    def save_template(self, name: str, yaml_text: str, *, run_id: str, actor_id: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO templates (name, yaml, source_run_id, created_at) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (name) DO UPDATE SET "
                "yaml = EXCLUDED.yaml, source_run_id = EXCLUDED.source_run_id, "
                "created_at = EXCLUDED.created_at",
                (name, yaml_text, run_id, _now()))
            self.events.emit(run_id, EventType.TEMPLATE_SAVED, actor_id, payload={"name": name})

    def get_template(self, name: str) -> str | None:
        row = self.db.fetchone("SELECT yaml FROM templates WHERE name = %s", (name,))
        return None if row is None else str(row["yaml"])

    def list_templates(self) -> list[dict[str, str | None]]:
        rows = self.db.fetchall(
            "SELECT name, source_run_id, created_at FROM templates ORDER BY name")
        return [{"name": r["name"], "source_run_id": r["source_run_id"],
                 "created_at": to_iso(r["created_at"])} for r in rows]

    def record_eval_result(self, result: EvalResult) -> EvalResult:
        d = result.model_dump()
        d["created_at"] = _utc(d["created_at"])
        cols = list(d)
        with self.db.transaction() as conn:
            conn.execute(
                f"INSERT INTO eval_results ({', '.join(cols)}) "
                f"VALUES ({', '.join('%s' for _ in cols)})", tuple(d.values()))
        return result

    def list_eval_results(self, eval_run_id: str | None = None) -> list[EvalResult]:
        if eval_run_id is None:
            rows = self.db.fetchall(f"SELECT {_EVAL_COLUMNS} FROM eval_results ORDER BY ord")
        else:
            rows = self.db.fetchall(
                f"SELECT {_EVAL_COLUMNS} FROM eval_results WHERE eval_run_id = %s ORDER BY ord",
                (eval_run_id,))
        return [EvalResult.model_validate(dict(r)) for r in rows]

    # ---- memos --------------------------------------------------------------
    def send_memo(self, memo: Memo) -> Memo:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO memos (id, run_id, kind, from_id, to_id, subject, body, "
                "artifact_refs_json, requires_response, thread_id, created_at, read_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    memo.id, memo.run_id, memo.kind, memo.from_id, memo.to_id, memo.subject,
                    memo.body, to_json(memo.artifact_refs), memo.requires_response,
                    memo.thread_id, _utc(memo.created_at), _utc(memo.read_at),
                ),
            )
            self.events.emit(memo.run_id, EventType.MEMO_SENT, memo.from_id,
                             target_id=memo.to_id,
                             payload={"memo_id": memo.id, "kind": memo.kind,
                                      "subject": memo.subject, "body": memo.body,
                                      "artifact_refs": list(memo.artifact_refs),
                                      "thread_id": memo.thread_id,
                                      "requires_response": memo.requires_response})
        return self._get_memo(memo.id)

    def _get_memo(self, memo_id: str) -> Memo:
        row = self.db.fetchone("SELECT * FROM memos WHERE id = %s", (memo_id,))
        if row is None:
            raise NotFound(f"memo {memo_id}")
        return _memo_from_row(row)

    def unread_memos(self, agent_id: str) -> list[Memo]:
        rows = self.db.fetchall(
            "SELECT * FROM memos WHERE to_id = %s AND read_at IS NULL "
            "ORDER BY created_at, ord", (agent_id,))
        return [_memo_from_row(r) for r in rows]

    def mark_read(self, memo_id: str, *, reader_id: str) -> Memo:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM memos WHERE id = %s FOR NO KEY UPDATE",
                               (memo_id,)).fetchone()
            if row is None:
                raise NotFound(f"memo {memo_id}")
            memo = _memo_from_row(row)
            if memo.read_at is not None:
                return memo
            conn.execute("UPDATE memos SET read_at = %s WHERE id = %s", (_now(), memo_id))
            self.events.emit(memo.run_id, EventType.MEMO_READ, reader_id, target_id=memo_id)
        return self._get_memo(memo_id)

    def agents_with_unread(self, run_id: str) -> list[str]:
        rows = self.db.fetchall(
            "SELECT a.id FROM agents a WHERE a.run_id = %s AND a.status = 'active' AND EXISTS "
            "(SELECT 1 FROM memos m WHERE m.to_id = a.id AND m.run_id = %s "
            "AND m.read_at IS NULL) ORDER BY a.ord", (run_id, run_id))
        return [r["id"] for r in rows]

    def list_memos(self, run_id: str) -> list[Memo]:
        rows = self.db.fetchall("SELECT * FROM memos WHERE run_id = %s ORDER BY ord", (run_id,))
        return [_memo_from_row(r) for r in rows]

    # ---- ledger -------------------------------------------------------------
    def add_ledger_entry(self, entry: LedgerEntry) -> LedgerEntry:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO ledger (id, run_id, agent_id, model, tokens_in, tokens_out, usd, "
                "created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (entry.id, entry.run_id, entry.agent_id, entry.model, entry.tokens_in,
                 entry.tokens_out, entry.usd, _utc(entry.created_at)),
            )
            self.events.emit(entry.run_id, EventType.BUDGET_CHARGED, entry.agent_id,
                             payload={"model": entry.model, "tokens_in": entry.tokens_in,
                                      "tokens_out": entry.tokens_out, "usd": entry.usd},
                             tokens_in=entry.tokens_in, tokens_out=entry.tokens_out,
                             cost_usd=entry.usd)
        return entry

    def agent_spent(self, agent_id: str) -> float:
        row = self.db.fetchone("SELECT COALESCE(SUM(usd), 0.0) AS s FROM ledger "
                               "WHERE agent_id = %s", (agent_id,))
        return float(row["s"]) if row is not None else 0.0

    def run_spent(self, run_id: str) -> float:
        row = self.db.fetchone("SELECT COALESCE(SUM(usd), 0.0) AS s FROM ledger "
                               "WHERE run_id = %s", (run_id,))
        return float(row["s"]) if row is not None else 0.0

    def spend_by_agent(self, run_id: str) -> dict[str, float]:
        rows = self.db.fetchall(
            "SELECT agent_id, SUM(usd) AS s FROM ledger WHERE run_id = %s "
            "GROUP BY agent_id ORDER BY MIN(ord)", (run_id,))
        return {r["agent_id"]: float(r["s"]) for r in rows}

    # ---- artifacts ----------------------------------------------------------
    def record_artifact(self, artifact: Artifact) -> Artifact:
        with self.db.transaction() as conn:
            conn.execute(
                f"INSERT INTO artifacts ({_ARTIFACT_COLUMNS}) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (artifact.id, artifact.run_id, artifact.path, artifact.sha256,
                 artifact.author_id, _utc(artifact.created_at)),
            )
            self.events.emit(artifact.run_id, EventType.ARTIFACT_WRITTEN, artifact.author_id,
                             payload={"artifact_id": artifact.id, "path": artifact.path,
                                      "sha256": artifact.sha256})
        return self.get_artifact(artifact.id)

    def get_artifact(self, artifact_id: str) -> Artifact:
        row = self.db.fetchone(f"SELECT {_ARTIFACT_COLUMNS} FROM artifacts WHERE id = %s",
                               (artifact_id,))
        if row is None:
            raise NotFound(f"artifact {artifact_id}")
        return Artifact.model_validate(dict(row))

    def list_artifacts(self, run_id: str) -> list[Artifact]:
        rows = self.db.fetchall(
            f"SELECT {_ARTIFACT_COLUMNS} FROM artifacts WHERE run_id = %s ORDER BY ord",
            (run_id,))
        return [Artifact.model_validate(dict(r)) for r in rows]
