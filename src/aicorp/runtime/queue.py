"""Run queue and worker processes (V6 S1, Part D V6: "queue and worker processes for
concurrent runs"). FROZEN interface (Phase 0); stream S1 implements.

A job is one owner action on one run: start a run, approve its org, or answer a meeting
seat. `aicorp submit` (and later the API) puts jobs on a durable queue; any number of
`aicorp worker` processes claim and run them. Every job carries its run_id, chosen at
submit time, so its job.* events land on that run's log.

Rules:
- Claiming is atomic: two workers never run the same job (one DB transaction per claim).
- At most one job per run is running at a time (a run's graph has one driver); jobs of
  DIFFERENT runs run concurrently, each with its own Services + Company built like the
  CLI does (aicorp.cli.services_for), so runs never share in-memory state or budgets.
- A worker that dies leaves its job "claimed"; after `lease_s` without a heartbeat another
  worker may re-claim it (the run then continues from its checkpoint: V5 resume).
- Events: job.queued (submit), job.claimed (claim), job.done (finish; payload ok/error).
- The queue lives in the same database as the store (SQLite file or Postgres).

Implementation notes (S1):
- Table `jobs` is created on open (CREATE TABLE IF NOT EXISTS) in the store's database.
  Every job row change and its job.* event are written in ONE store transaction, through
  the store's own event log, so the run's hash chain stays intact.
- Jobs of one run are claimed in submit order: a queued job is ready only when no earlier
  job of the same run is still queued or claimed. So an approve job queued right after a
  start job becomes ready once the start job is done (or failed), and a run never has two
  jobs in progress. A claimed job whose lease ran out counts as pending again.
- SQLite: a claim runs under BEGIN IMMEDIATE (the database write lock), so claims from
  any number of processes are serialised. Postgres: under a transaction-scoped advisory
  lock.
- The lease is stored per job (`lease_until`): claim and heartbeat push it to now +
  lease_s. Heartbeats refresh the lease only (no status change, no event).
"""

from __future__ import annotations

import json
import logging
import os
import socket
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from aicorp.errors import AicorpError, NotFound
from aicorp.models.events import EventType
from aicorp.models.org import OWNER, new_id, utcnow

_log = logging.getLogger(__name__)

# review / resume: cloud mode (api/queue_runner.py) hands those API actions to workers too.
JobKind = Literal["start", "approve", "say", "review", "resume"]
JOB_KINDS: tuple[str, ...] = ("start", "approve", "say", "review", "resume")
JobStatus = Literal["queued", "claimed", "done", "failed"]


class Job(BaseModel):
    id: str = Field(default_factory=new_id)
    run_id: str  # fixed at submit time (a start job pre-assigns the new run's id)
    kind: JobKind
    # start: {"goal", "budget_usd", "template"}; approve: {"approved", "note"};
    # say: {"say": text} or {"skip": True, "skip_meetings": bool}
    args: dict[str, Any] = Field(default_factory=dict)
    # Cloud mode: the client's idempotency key; a second submit with the same one returns
    # the first job (unique index), so a retried or doubled run start makes one run.
    request_id: str | None = None
    status: JobStatus = "queued"
    worker_id: str | None = None
    attempts: int = 0
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    claimed_at: datetime | None = None
    heartbeat_at: datetime | None = None
    finished_at: datetime | None = None


class JobQueue(Protocol):
    def submit(self, job: Job) -> Job:
        """Persist the job (status queued) and emit job.queued on job.run_id."""
        ...

    def claim(self, worker_id: str, *, lease_s: float = 300.0) -> Job | None:
        """Atomically take the oldest queued job whose run has no job in progress (or a
        claimed job whose lease expired). Emits job.claimed. None when nothing is ready."""
        ...

    def heartbeat(self, job_id: str, worker_id: str) -> None: ...

    def finish(self, job_id: str, worker_id: str, *, ok: bool, error: str | None = None
               ) -> Job:
        """Mark done/failed and emit job.done (payload: job_id, kind, ok, error)."""
        ...

    def get(self, job_id: str) -> Job: ...

    def list(self, *, run_id: str | None = None, status: JobStatus | None = None
             ) -> list[Job]: ...


class LeaseLost(AicorpError):
    """The job is no longer claimed by this worker (its lease ran out and another worker
    took it, or it already finished)."""


# ---- SQL --------------------------------------------------------------------------------

_SQLITE_DDL = (
    "CREATE TABLE IF NOT EXISTS jobs ("
    " seq          INTEGER PRIMARY KEY AUTOINCREMENT,"
    " id           TEXT NOT NULL UNIQUE,"
    " run_id       TEXT NOT NULL,"
    " kind         TEXT NOT NULL,"
    " args_json    TEXT NOT NULL DEFAULT '{}',"
    " status       TEXT NOT NULL,"
    " worker_id    TEXT,"
    " attempts     INTEGER NOT NULL DEFAULT 0,"
    " error        TEXT,"
    " lease_s      REAL,"
    " lease_until  TEXT,"
    " created_at   TEXT NOT NULL,"
    " claimed_at   TEXT,"
    " heartbeat_at TEXT,"
    " finished_at  TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, seq)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_run ON jobs(run_id, seq)",
    "CREATE TABLE IF NOT EXISTS workers (id TEXT PRIMARY KEY, seen_at TEXT NOT NULL)",
)

_PG_DDL = (
    "CREATE TABLE IF NOT EXISTS jobs ("
    " seq          BIGSERIAL PRIMARY KEY,"
    " id           TEXT NOT NULL UNIQUE,"
    " run_id       TEXT NOT NULL,"
    " kind         TEXT NOT NULL,"
    " args_json    TEXT NOT NULL DEFAULT '{}',"
    " status       TEXT NOT NULL,"
    " worker_id    TEXT,"
    " attempts     INTEGER NOT NULL DEFAULT 0,"
    " error        TEXT,"
    " lease_s      DOUBLE PRECISION,"
    " lease_until  TEXT,"
    " created_at   TEXT NOT NULL,"
    " claimed_at   TEXT,"
    " heartbeat_at TEXT,"
    " finished_at  TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, seq)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_run ON jobs(run_id, seq)",
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS request_id TEXT",
    "CREATE TABLE IF NOT EXISTS workers (id TEXT PRIMARY KEY, seen_at TEXT NOT NULL)",
)
_REQUEST_INDEX = "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_request ON jobs(request_id)"

# Arbitrary advisory-lock keys ("AICORPJQ", "AICORPJD").
_PG_CLAIM_LOCK = 0x41_49_43_4F_52_50_4A_51
_PG_DDL_LOCK = 0x41_49_43_4F_52_50_4A_44

# A job is "pending" for its run while queued, or claimed with a live lease. `?` stands for
# the time now (ISO, lexicographically ordered).
_READY_SQL = (
    "SELECT * FROM jobs j WHERE "
    "(j.status = 'queued' OR (j.status = 'claimed' AND j.lease_until < ?)) "
    "AND NOT EXISTS (SELECT 1 FROM jobs e WHERE e.run_id = j.run_id AND e.seq <> j.seq AND ("
    "  (e.status = 'claimed' AND e.lease_until >= ?)"
    "  OR (e.seq < j.seq AND e.status IN ('queued', 'claimed')))) "
    "ORDER BY j.seq LIMIT 1"
)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def _now() -> datetime:
    return datetime.now(UTC)


def _job_from_row(row: Any) -> Job:
    r = dict(row)
    return Job.model_validate({
        "id": r["id"],
        "run_id": r["run_id"],
        "kind": r["kind"],
        "args": json.loads(r["args_json"] or "{}"),
        "request_id": r.get("request_id"),
        "status": r["status"],
        "worker_id": r["worker_id"],
        "attempts": r["attempts"],
        "error": r["error"],
        "created_at": r["created_at"],
        "claimed_at": r["claimed_at"],
        "heartbeat_at": r["heartbeat_at"],
        "finished_at": r["finished_at"],
    })


class SqlJobQueue:
    """JobQueue on the store's database (SQLite or Postgres). Uses the store's own
    connection/transaction helper (`store.db`) and event log (`store.events`), so a job row
    change and its job.* event commit together."""

    def __init__(self, store: Any, *, owns_store: bool = False) -> None:
        self.store = store
        self.db = store.db
        self._owns_store = owns_store
        self.postgres = type(store).__name__ == "PostgresStore"
        self._ph = "%s" if self.postgres else "?"
        self._ensure_table()

    # ---- plumbing ---------------------------------------------------------------------

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.postgres else sql

    def _ensure_table(self) -> None:
        with self.db.transaction() as conn:
            if self.postgres:
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (_PG_DDL_LOCK,))
                for stmt in _PG_DDL:
                    conn.execute(stmt)
            else:
                for stmt in _SQLITE_DDL:
                    conn.execute(stmt)
                cols = {row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
                if "request_id" not in cols:  # a queue created before the cloud stack
                    conn.execute("ALTER TABLE jobs ADD COLUMN request_id TEXT")
            conn.execute(_REQUEST_INDEX)

    def _fetchone(self, conn: Any, sql: str, params: tuple[Any, ...]) -> Any:
        return conn.execute(self._sql(sql), params).fetchone()

    def close(self) -> None:
        if self._owns_store:
            close = getattr(self.store, "close", None)
            if callable(close):
                close()

    # ---- JobQueue ---------------------------------------------------------------------

    def submit(self, job: Job) -> Job:
        """With job.request_id: a request id already queued returns that job instead (no
        new row, no event); check its run_id."""
        if job.kind not in JOB_KINDS:
            raise ValueError(f"unknown job kind {job.kind!r}")
        with self.db.transaction() as conn:
            cur = conn.execute(self._sql(
                "INSERT INTO jobs (id, run_id, kind, args_json, status, attempts, "
                "created_at, request_id) VALUES (?, ?, ?, ?, 'queued', 0, ?, ?) "
                "ON CONFLICT (request_id) DO NOTHING"),
                (job.id, job.run_id, job.kind, json.dumps(job.args, default=str),
                 _iso(job.created_at), job.request_id))
            if job.request_id is not None and cur.rowcount == 0:
                row = self._fetchone(conn, "SELECT * FROM jobs WHERE request_id = ?",
                                     (job.request_id,))
                return _job_from_row(row)
            self.store.events.emit(
                job.run_id, EventType.JOB_QUEUED, OWNER,
                payload={"job_id": job.id, "kind": job.kind, "args": _public_args(job)})
        return self.get(job.id)

    def claim(self, worker_id: str, *, lease_s: float = 300.0) -> Job | None:
        lease_s = max(float(lease_s), 0.0)
        with self.db.transaction() as conn:
            if self.postgres:
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (_PG_CLAIM_LOCK,))
            now = _now()
            now_s = _iso(now)
            row = self._fetchone(conn, _READY_SQL, (now_s, now_s))
            if row is None:
                return None
            prev = _job_from_row(row)
            reclaimed = prev.status == "claimed"
            until = _iso(now + timedelta(seconds=lease_s))
            conn.execute(self._sql(
                "UPDATE jobs SET status = 'claimed', worker_id = ?, attempts = attempts + 1, "
                "claimed_at = ?, heartbeat_at = ?, lease_s = ?, lease_until = ? "
                "WHERE id = ?"), (worker_id, now_s, now_s, lease_s, until, prev.id))
            payload: dict[str, Any] = {"job_id": prev.id, "kind": prev.kind,
                                       "worker_id": worker_id, "attempt": prev.attempts + 1}
            if reclaimed:
                payload["reclaimed_from"] = prev.worker_id
            self.store.events.emit(prev.run_id, EventType.JOB_CLAIMED, worker_id,
                                   target_id=prev.id, payload=payload)
            row = self._fetchone(conn, "SELECT * FROM jobs WHERE id = ?", (prev.id,))
        return _job_from_row(row)

    def heartbeat(self, job_id: str, worker_id: str) -> None:
        """Push the lease forward. Raises LeaseLost when the job is not (or no longer)
        claimed by worker_id."""
        with self.db.transaction() as conn:
            row = self._fetchone(conn, "SELECT * FROM jobs WHERE id = ?", (job_id,))
            if row is None:
                raise NotFound(f"job {job_id}")
            r = dict(row)
            if r["status"] != "claimed" or r["worker_id"] != worker_id:
                raise LeaseLost(f"job {job_id} is not claimed by {worker_id}")
            now = _now()
            until = _iso(now + timedelta(seconds=float(r["lease_s"] or 0.0)))
            conn.execute(self._sql(
                "UPDATE jobs SET heartbeat_at = ?, lease_until = ? WHERE id = ?"),
                (_iso(now), until, job_id))

    def finish(self, job_id: str, worker_id: str, *, ok: bool, error: str | None = None
               ) -> Job:
        with self.db.transaction() as conn:
            row = self._fetchone(conn, "SELECT * FROM jobs WHERE id = ?", (job_id,))
            if row is None:
                raise NotFound(f"job {job_id}")
            job = _job_from_row(row)
            if job.status != "claimed" or job.worker_id != worker_id:
                raise LeaseLost(f"job {job_id} is not claimed by {worker_id} "
                                f"(status {job.status}, worker {job.worker_id})")
            status = "done" if ok else "failed"
            conn.execute(self._sql(
                "UPDATE jobs SET status = ?, error = ?, finished_at = ?, lease_until = NULL "
                "WHERE id = ?"), (status, error, _iso(_now()), job_id))
            self.store.events.emit(
                job.run_id, EventType.JOB_DONE, worker_id, target_id=job_id,
                payload={"job_id": job_id, "kind": job.kind, "ok": ok, "error": error,
                         "attempt": job.attempts})
            row = self._fetchone(conn, "SELECT * FROM jobs WHERE id = ?", (job_id,))
        return _job_from_row(row)

    def beat_worker(self, worker_id: str) -> None:
        """A worker is alive (cloud health: GET /api/health counts recent ones)."""
        with self.db.transaction() as conn:
            conn.execute(self._sql(
                "INSERT INTO workers (id, seen_at) VALUES (?, ?) "
                "ON CONFLICT (id) DO UPDATE SET seen_at = excluded.seen_at"),
                (worker_id, _iso(_now())))

    def workers_seen(self, within_s: float = 60.0) -> int:
        since = _iso(_now() - timedelta(seconds=within_s))
        row = self.db.fetchone(self._sql("SELECT COUNT(*) AS n FROM workers WHERE seen_at >= ?"),
                               (since,))
        return int(dict(row)["n"]) if row is not None else 0

    def pending(self, run_id: str) -> bool:
        """A job of the run is queued, or claimed with a live lease."""
        now = _iso(_now())
        row = self.db.fetchone(self._sql(
            "SELECT 1 AS one FROM jobs WHERE run_id = ? AND (status = 'queued' OR "
            "(status = 'claimed' AND lease_until >= ?)) LIMIT 1"), (run_id, now))
        return row is not None

    def get(self, job_id: str) -> Job:
        row = self.db.fetchone(self._sql("SELECT * FROM jobs WHERE id = ?"), (job_id,))
        if row is None:
            raise NotFound(f"job {job_id}")
        return _job_from_row(row)

    def list(self, *, run_id: str | None = None, status: JobStatus | None = None
             ) -> list[Job]:
        where: list[str] = []
        params: list[Any] = []
        if run_id is not None:
            where.append("run_id = ?")
            params.append(run_id)
        if status is not None:
            where.append("status = ?")
            params.append(status)
        sql = "SELECT * FROM jobs" + (f" WHERE {' AND '.join(where)}" if where else "")
        rows = self.db.fetchall(self._sql(sql + " ORDER BY seq"), tuple(params))
        return [_job_from_row(r) for r in rows]


def _public_args(job: Job) -> dict[str, Any]:
    """Job args for the event payload (goal, budget, template, flags; never secrets)."""
    return {k: v for k, v in job.args.items() if isinstance(v, (str, int, float, bool))
            or v is None}


def open_queue(settings: Any) -> JobQueue:
    """The queue for settings (SQLite or Postgres, same database as the store)."""
    from aicorp.bus.factory import open_store

    return SqlJobQueue(open_store(settings), owns_store=True)


# ---- worker -----------------------------------------------------------------------------

DEFAULT_LEASE_S = 300.0


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{new_id()[-6:]}"


MIN_LEASE_S = 5.0


def _lease_from_env() -> float:
    """AICORP_JOB_LEASE_S, guarded: an unparsable value falls back to the default and a
    tiny one is raised to MIN_LEASE_S (0 would let every claimed job be re-claimed at once)."""
    raw = os.environ.get("AICORP_JOB_LEASE_S")
    if not raw:
        return DEFAULT_LEASE_S
    try:
        value = float(raw)
    except ValueError:
        _log.warning("ignoring AICORP_JOB_LEASE_S=%r (not a number)", raw)
        return DEFAULT_LEASE_S
    return max(value, MIN_LEASE_S) if value == value else DEFAULT_LEASE_S


def run_worker(settings: Any, *, worker_id: str | None = None, once: bool = False,
               fake: bool = False, demo: str | None = None, poll_s: float = 1.0,
               max_parallel: int = 4, on_lease_lost: Any = None) -> int:
    """`aicorp worker`: claim and run jobs until stopped (or, with once=True, until the
    queue has nothing ready). Runs up to max_parallel jobs at a time (threads), each with
    its own Services + Company. Returns the number of jobs run."""
    from aicorp.runtime.worker_cli import Worker

    worker = Worker(settings, worker_id=worker_id or default_worker_id(), fake=fake,
                    demo=demo or "todo", max_parallel=max_parallel,
                    lease_s=_lease_from_env(), on_lease_lost=on_lease_lost)
    return worker.run(once=once, poll_s=poll_s)


__all__ = ["JOB_KINDS", "Job", "JobKind", "JobQueue", "JobStatus", "LeaseLost", "SqlJobQueue",
           "open_queue", "run_worker", "default_worker_id"]
