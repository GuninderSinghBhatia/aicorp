"""V6 S1: the durable job queue (runtime/queue.py) on the SQLite store."""

from __future__ import annotations

import os
import threading
import time
from collections import Counter
from collections.abc import Iterator

import pytest

from aicorp.bus.hashchain import verify
from aicorp.config import Settings
from aicorp.errors import NotFound
from aicorp.models.events import EventType
from aicorp.runtime.queue import Job, LeaseLost, SqlJobQueue, open_queue


@pytest.fixture
def queue(settings: Settings) -> Iterator[SqlJobQueue]:
    q = open_queue(settings)
    assert isinstance(q, SqlJobQueue)
    yield q
    q.close()


def _events(q: SqlJobQueue, run_id: str) -> list[str]:
    return [str(e.type) for e in q.store.events.query(run_id)]


def test_submit_persists_and_emits_job_queued(queue: SqlJobQueue) -> None:
    job = queue.submit(Job(run_id="r1", kind="start", args={"goal": "g", "budget_usd": 1.0}))
    assert job.status == "queued" and job.attempts == 0
    assert queue.get(job.id).args == {"goal": "g", "budget_usd": 1.0}
    events = queue.store.events.query("r1")
    assert [str(e.type) for e in events] == ["job.queued"]
    assert events[0].payload["job_id"] == job.id and events[0].payload["kind"] == "start"
    with pytest.raises(NotFound):
        queue.get("nope")


def test_queue_is_durable_across_connections(settings: Settings, queue: SqlJobQueue) -> None:
    job = queue.submit(Job(run_id="r1", kind="start"))
    other = open_queue(settings)
    try:
        assert other.get(job.id).status == "queued"
        claimed = other.claim("w2")
        assert claimed is not None and claimed.id == job.id
    finally:
        other.close()  # type: ignore[attr-defined]
    assert queue.get(job.id).status == "claimed"


def test_claim_emits_and_marks_claimed(queue: SqlJobQueue) -> None:
    job = queue.submit(Job(run_id="r1", kind="start"))
    claimed = queue.claim("w1", lease_s=60)
    assert claimed is not None and claimed.id == job.id
    assert claimed.status == "claimed" and claimed.worker_id == "w1" and claimed.attempts == 1
    assert claimed.claimed_at is not None and claimed.heartbeat_at is not None
    assert queue.claim("w2") is None  # nothing else ready
    assert _events(queue, "r1") == ["job.queued", "job.claimed"]
    done = queue.finish(job.id, "w1", ok=True)
    assert done.status == "done" and done.finished_at is not None and done.error is None
    last = queue.store.events.query("r1")[-1]
    assert last.type == EventType.JOB_DONE
    assert last.payload == {"job_id": job.id, "kind": "start", "ok": True, "error": None,
                            "attempt": 1}


def test_failed_job_records_error(queue: SqlJobQueue) -> None:
    job = queue.submit(Job(run_id="r1", kind="approve"))
    assert queue.claim("w1") is not None
    failed = queue.finish(job.id, "w1", ok=False, error="boom")
    assert failed.status == "failed" and failed.error == "boom"
    assert queue.store.events.query("r1")[-1].payload["ok"] is False


def test_jobs_of_one_run_run_in_order_one_at_a_time(queue: SqlJobQueue) -> None:
    start = queue.submit(Job(run_id="A", kind="start"))
    approve = queue.submit(Job(run_id="A", kind="approve"))
    other = queue.submit(Job(run_id="B", kind="start"))
    first = queue.claim("w1")
    assert first is not None and first.id == start.id
    # A's approve waits for A's start; B's start is free.
    second = queue.claim("w2")
    assert second is not None and second.id == other.id
    assert queue.claim("w3") is None
    queue.finish(start.id, "w1", ok=True)
    third = queue.claim("w3")
    assert third is not None and third.id == approve.id


def test_failed_job_unblocks_the_next_job_of_its_run(queue: SqlJobQueue) -> None:
    start = queue.submit(Job(run_id="A", kind="start"))
    approve = queue.submit(Job(run_id="A", kind="approve"))
    assert queue.claim("w1") is not None
    queue.finish(start.id, "w1", ok=False, error="x")
    nxt = queue.claim("w1")
    assert nxt is not None and nxt.id == approve.id


def test_expired_lease_is_reclaimed(queue: SqlJobQueue) -> None:
    job = queue.submit(Job(run_id="r1", kind="start"))
    assert queue.claim("dead", lease_s=0.05) is not None
    assert queue.claim("w2", lease_s=60) is None  # lease still live
    time.sleep(0.1)
    again = queue.claim("w2", lease_s=60)
    assert again is not None and again.id == job.id
    assert again.worker_id == "w2" and again.attempts == 2
    claimed = [e for e in queue.store.events.query("r1") if e.type == EventType.JOB_CLAIMED]
    assert [e.payload.get("reclaimed_from") for e in claimed] == [None, "dead"]
    # The dead worker coming back cannot finish or heartbeat a job it no longer holds.
    with pytest.raises(LeaseLost):
        queue.finish(job.id, "dead", ok=True)
    with pytest.raises(LeaseLost):
        queue.heartbeat(job.id, "dead")
    assert queue.finish(job.id, "w2", ok=True).status == "done"


def test_heartbeat_keeps_the_lease(queue: SqlJobQueue) -> None:
    job = queue.submit(Job(run_id="r1", kind="start"))
    assert queue.claim("w1", lease_s=0.3) is not None
    for _ in range(4):
        time.sleep(0.1)
        queue.heartbeat(job.id, "w1")
        assert queue.claim("w2", lease_s=60) is None
    time.sleep(0.4)
    assert queue.claim("w2", lease_s=60) is not None


def test_a_live_reclaimed_job_still_blocks_its_run(queue: SqlJobQueue) -> None:
    start = queue.submit(Job(run_id="A", kind="start"))
    queue.submit(Job(run_id="A", kind="approve"))
    assert queue.claim("dead", lease_s=0.05) is not None
    time.sleep(0.1)
    # The expired start is the oldest pending job of A, so it is re-claimed (not approve).
    again = queue.claim("w2", lease_s=60)
    assert again is not None and again.id == start.id
    assert queue.claim("w3") is None


def test_list_filters(queue: SqlJobQueue) -> None:
    a = queue.submit(Job(run_id="A", kind="start"))
    queue.submit(Job(run_id="B", kind="start"))
    queue.claim("w1")
    assert [j.id for j in queue.list(run_id="A")] == [a.id]
    assert [j.status for j in queue.list()] == ["claimed", "queued"]
    assert [j.run_id for j in queue.list(status="queued")] == ["B"]


def test_job_events_keep_the_hash_chain(queue: SqlJobQueue) -> None:
    for kind in ("start", "approve"):
        queue.submit(Job(run_id="A", kind=kind))  # type: ignore[arg-type]
    for _ in range(2):
        job = queue.claim("w1")
        assert job is not None
        queue.finish(job.id, "w1", ok=True)
    events = queue.store.events.query("A")
    assert len(events) == 6
    ok, bad, reason = verify(events, queue.store.events.hashes("A"))
    assert ok, (bad, reason)


def test_concurrent_claims_from_threads_never_double_claim(settings: Settings) -> None:
    setup = open_queue(settings)
    ids = {setup.submit(Job(run_id=f"r{i}", kind="start")).id for i in range(40)}
    setup.close()  # type: ignore[attr-defined]
    got: list[str] = []
    lock = threading.Lock()

    def worker(n: int) -> None:
        q = open_queue(settings)  # own connection, like a separate process
        try:
            while True:
                job = q.claim(f"w{n}")
                if job is None:
                    return
                with lock:
                    got.append(job.id)
                q.finish(job.id, f"w{n}", ok=True)
        finally:
            q.close()  # type: ignore[attr-defined]

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert Counter(got).most_common(1)[0][1] == 1
    assert set(got) == ids


@pytest.mark.skipif(not os.environ.get("AICORP_TEST_DATABASE_URL"),
                    reason="AICORP_TEST_DATABASE_URL is not set")
def test_postgres_queue_round_trip(settings: Settings) -> None:
    settings.database_url = os.environ["AICORP_TEST_DATABASE_URL"]
    q = open_queue(settings)
    try:
        assert isinstance(q, SqlJobQueue) and q.postgres
        job = q.submit(Job(run_id=f"pg-{os.getpid()}-{time.time_ns()}", kind="start"))
        claimed = q.claim("w1")
        while claimed is not None and claimed.id != job.id:  # leftovers from other runs
            q.finish(claimed.id, "w1", ok=False, error="test cleanup")
            claimed = q.claim("w1")
        assert claimed is not None
        assert q.finish(job.id, "w1", ok=True).status == "done"
        ok, _, reason = verify(q.store.events.query(job.run_id),
                               q.store.events.hashes(job.run_id))
        assert ok, reason
    finally:
        q.close()
