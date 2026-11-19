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
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from aicorp.models.org import new_id, utcnow

JobKind = Literal["start", "approve", "say"]
JobStatus = Literal["queued", "claimed", "done", "failed"]


class Job(BaseModel):
    id: str = Field(default_factory=new_id)
    run_id: str  # fixed at submit time (a start job pre-assigns the new run's id)
    kind: JobKind
    # start: {"goal", "budget_usd", "template"}; approve: {"approved", "note"};
    # say: {"say": text} or {"skip": True, "skip_meetings": bool}
    args: dict[str, Any] = Field(default_factory=dict)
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


def open_queue(settings: Any) -> JobQueue:
    """The queue for settings (SQLite or Postgres, same database as the store)."""
    raise NotImplementedError("V6 S1 implements open_queue")


def run_worker(settings: Any, *, worker_id: str | None = None, once: bool = False,
               fake: bool = False, demo: str | None = None, poll_s: float = 1.0,
               max_parallel: int = 4) -> int:
    """`aicorp worker`: claim and run jobs until stopped (or, with once=True, until the
    queue has nothing ready). Runs up to max_parallel jobs at a time (threads), each with
    its own Services + Company. Returns the number of jobs run."""
    raise NotImplementedError("V6 S1 implements run_worker")
