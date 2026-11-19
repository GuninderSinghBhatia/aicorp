"""V6 S1: `aicorp submit | worker | jobs` and the worker loop (fake LLM, no meetings)."""

from __future__ import annotations

import json
import time

import pytest

from aicorp import cli
from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL
from aicorp.models.events import EventType
from aicorp.runtime.queue import Job, open_queue, run_worker
from aicorp.runtime.worker_cli import submit_run


@pytest.fixture
def env(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """CLI commands read Settings.from_env: point them at the test home, subprocess
    sandbox, no meetings."""
    monkeypatch.setenv("AICORP_HOME", str(settings.home))
    monkeypatch.setenv("AICORP_SANDBOX", "subprocess")
    monkeypatch.setenv("AICORP_MEETINGS", "")
    monkeypatch.delenv("AICORP_DATABASE_URL", raising=False)
    return settings


def _work(settings: Settings, **kw: object) -> int:
    return run_worker(settings, once=True, fake=True, demo="todo", poll_s=0.05,
                      **kw)  # type: ignore[arg-type]


def _run(settings: Settings, run_id: str):  # noqa: ANN202
    services = cli.offline_services(settings.model_copy(deep=True))
    try:
        return services.store.get_run(run_id)
    finally:
        services.store.close()  # type: ignore[attr-defined]


def _jobs(settings: Settings, run_id: str) -> list[Job]:
    q = open_queue(settings)
    try:
        return q.list(run_id=run_id)
    finally:
        q.close()  # type: ignore[attr-defined]


def _types(settings: Settings, run_id: str) -> list[str]:
    services = cli.offline_services(settings.model_copy(deep=True))
    try:
        return [str(e.type) for e in services.store.events.query(run_id)]
    finally:
        services.store.close()  # type: ignore[attr-defined]


def test_cli_submit_worker_jobs_end_to_end(env: Settings, capsys: pytest.CaptureFixture[str]
                                           ) -> None:
    assert cli.main(["submit", DEMO_GOAL, "--yes", "--budget", "1"]) == 0
    out = capsys.readouterr().out
    run_id = out.split("run_id: ", 1)[1].split()[0]
    assert "queued start job" in out and "queued approve job" in out

    assert cli.main(["jobs", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [(j["kind"], j["status"]) for j in listed] == [("start", "queued"),
                                                          ("approve", "queued")]

    assert cli.main(["worker", "--once", "--fake", "--parallel", "2"]) == 0
    assert "worker ran 2 job(s)" in capsys.readouterr().out

    run = _run(env, run_id)
    assert run.status == "finished", run.failure_reason
    assert [(j.kind, j.status, j.attempts) for j in _jobs(env, run_id)] == [
        ("start", "done", 1), ("approve", "done", 1)]
    types = _types(env, run_id)
    assert types[:2] == ["job.queued", "job.queued"]
    assert types.count("job.claimed") == 2 and types.count("job.done") == 2
    # The approve job is claimed only after the start job is done.
    done_start = types.index("job.done")
    assert types.index("org.approved") > done_start
    assert types[-1] == "job.done"

    assert cli.main(["jobs", "--run", run_id]) == 0
    table = capsys.readouterr().out
    assert "start" in table and "approve" in table and "done" in table
    assert cli.main(["audit", run_id]) == 0


def test_cli_submit_validates(env: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["submit", "x", "--budget", "0"]) == 2
    assert cli.main(["submit", "   "]) == 2
    assert cli.main(["worker", "--parallel", "0"]) == 2
    assert cli.main(["jobs"]) == 0
    assert "No jobs." in capsys.readouterr().out


def test_submit_without_yes_parks_at_approval(env: Settings) -> None:
    run_id, jobs = submit_run(env, DEMO_GOAL, budget_usd=1.0)
    assert [j.kind for j in jobs] == ["start"]
    assert _work(env) == 1
    assert _run(env, run_id).status == "awaiting_approval"
    # The owner approves later through the queue.
    q = open_queue(env)
    q.submit(Job(run_id=run_id, kind="approve", args={"approved": True}))
    q.close()  # type: ignore[attr-defined]
    assert _work(env) == 1
    assert _run(env, run_id).status == "finished"


def test_approve_job_for_a_run_not_awaiting_approval_fails(env: Settings) -> None:
    q = open_queue(env)
    q.submit(Job(run_id="no-such-run", kind="approve", args={"approved": True}))
    q.close()  # type: ignore[attr-defined]
    assert _work(env) == 1
    [job] = _jobs(env, "no-such-run")
    assert job.status == "failed" and "unknown run" in (job.error or "")


def test_job_of_a_killed_run_is_not_run(env: Settings) -> None:
    run_id, _ = submit_run(env, DEMO_GOAL, budget_usd=1.0)
    assert _work(env) == 1
    assert _run(env, run_id).status == "awaiting_approval"
    q = open_queue(env)
    q.submit(Job(run_id=run_id, kind="approve", args={"approved": True}))
    q.close()  # type: ignore[attr-defined]
    assert cli.main(["kill", run_id, "--reason", "test"]) == 0
    assert _work(env) == 1
    run = _run(env, run_id)
    assert run.status == "halted" and run.failure_reason == "killswitch"
    approve = _jobs(env, run_id)[-1]
    assert approve.status == "failed" and approve.error == "run killed"
    types = _types(env, run_id)
    assert "org.approved" not in types
    assert types.index("killswitch.engaged") < types.index("run.failed")


def test_dead_workers_start_job_is_reclaimed_and_run(env: Settings) -> None:
    run_id, [start] = submit_run(env, DEMO_GOAL, budget_usd=1.0)
    q = open_queue(env)
    assert q.claim("dead-worker", lease_s=0.05) is not None
    q.close()  # type: ignore[attr-defined]
    time.sleep(0.1)
    assert _work(env) == 1
    job = _jobs(env, run_id)[0]
    assert job.status == "done" and job.attempts == 2 and job.worker_id != "dead-worker"
    assert _run(env, run_id).status == "awaiting_approval"


def test_reclaimed_start_job_continues_an_existing_run(env: Settings) -> None:
    """The dead worker created the run and reached the approval gate but died before
    finishing the job: the re-claim must not create the run twice."""
    from aicorp.runtime.company import Company

    run_id, [start] = submit_run(env, DEMO_GOAL, budget_usd=1.0)
    q = open_queue(env)
    assert q.claim("dead-worker", lease_s=0.05) is not None
    q.close()  # type: ignore[attr-defined]
    company = Company(cli.services_for(env.model_copy(deep=True), fake=True))
    company.start(DEMO_GOAL, budget_usd=1.0, run_id=run_id)
    company.close()
    company.services.store.close()  # type: ignore[attr-defined]
    time.sleep(0.1)
    assert _work(env) == 1
    job = _jobs(env, run_id)[0]
    assert job.status == "done" and job.attempts == 2
    assert _types(env, run_id).count("run.started") == 1
    assert _run(env, run_id).status == "awaiting_approval"


def test_dead_workers_approve_job_is_reclaimed(env: Settings) -> None:
    from aicorp.runtime.company import Company

    run2, _ = submit_run(env, DEMO_GOAL, budget_usd=1.0, approve=True)
    q = open_queue(env)
    start = q.claim("w-live", lease_s=60)
    assert start is not None and start.run_id == run2 and start.kind == "start"
    q.close()  # type: ignore[attr-defined]
    # Do the start job's work directly, finish it, then a worker that dies takes the
    # approve job before doing anything.

    company = Company(cli.services_for(env.model_copy(deep=True), fake=True))
    company.start(DEMO_GOAL, budget_usd=1.0, run_id=run2)
    company.close()
    company.services.store.close()  # type: ignore[attr-defined]
    q = open_queue(env)
    q.finish(start.id, "w-live", ok=True)
    approve = q.claim("dead-worker", lease_s=0.05)
    assert approve is not None and approve.kind == "approve"
    q.close()  # type: ignore[attr-defined]
    time.sleep(0.1)
    assert _work(env) == 1
    assert _run(env, run2).status == "finished"
    job = _jobs(env, run2)[-1]
    assert job.status == "done" and job.attempts == 2


def test_worker_returns_zero_on_an_empty_queue(env: Settings) -> None:
    assert _work(env) == 0


def test_worker_keeps_temp_dirs_out_of_run_ancestors(env: Settings,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """Shared-state fix: while a worker runs, tempfile points at <home>/tmp (never an
    ancestor of a workspace), and the previous temp dir comes back afterwards."""
    import tempfile

    before = tempfile.tempdir
    seen: list[str] = []
    real = cli.services_for

    def spy(*args: object, **kwargs: object):  # noqa: ANN202
        seen.append(tempfile.gettempdir())
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(cli, "services_for", spy)
    submit_run(env, DEMO_GOAL, budget_usd=1.0)
    assert _work(env) == 1
    assert seen and all(s == str(env.home / "tmp") for s in seen)
    assert tempfile.tempdir == before


def test_every_job_state_change_has_an_event(env: Settings) -> None:
    run_id, jobs = submit_run(env, DEMO_GOAL, budget_usd=1.0, approve=True)
    assert _work(env, max_parallel=2) == 2
    services = cli.offline_services(env.model_copy(deep=True))
    try:
        events = services.store.events.query(
            run_id, types=[EventType.JOB_QUEUED, EventType.JOB_CLAIMED, EventType.JOB_DONE])
    finally:
        services.store.close()  # type: ignore[attr-defined]
    per_job: dict[str, list[str]] = {}
    for e in events:
        per_job.setdefault(e.payload["job_id"], []).append(str(e.type))
    assert per_job == {j.id: ["job.queued", "job.claimed", "job.done"] for j in jobs}


# ---- V6 review fixes ------------------------------------------------------------------


def test_lease_env_is_guarded(monkeypatch) -> None:  # noqa: ANN001
    from aicorp.runtime import queue as q

    monkeypatch.setenv("AICORP_JOB_LEASE_S", "banana")
    assert q._lease_from_env() == q.DEFAULT_LEASE_S
    monkeypatch.setenv("AICORP_JOB_LEASE_S", "0")
    assert q._lease_from_env() == q.MIN_LEASE_S  # 0 would make every job instantly re-claimable
    monkeypatch.setenv("AICORP_JOB_LEASE_S", "nan")
    assert q._lease_from_env() == q.DEFAULT_LEASE_S
    monkeypatch.setenv("AICORP_JOB_LEASE_S", "90")
    assert q._lease_from_env() == 90.0
    monkeypatch.delenv("AICORP_JOB_LEASE_S")
    assert q._lease_from_env() == q.DEFAULT_LEASE_S


def test_a_lost_lease_fences_the_worker(settings) -> None:  # noqa: ANN001
    """The heartbeat finds the lease gone (another worker took the job): the worker's
    fencing hook fires, so a CLI worker exits instead of driving the run twice."""
    import threading

    from aicorp.runtime.queue import Job, LeaseLost
    from aicorp.runtime.worker_cli import Worker

    fenced: list[str] = []
    w = Worker(settings, worker_id="w1", lease_s=0.3, on_lease_lost=lambda j: fenced.append(j.id))

    class _Queue:
        def heartbeat(self, job_id: str, worker_id: str) -> None:
            raise LeaseLost("taken")

    w.queue = _Queue()  # type: ignore[assignment]
    gate = threading.Event()
    t = threading.Thread(target=gate.wait, daemon=True)
    t.start()
    w._active["j1"] = (Job(id="j1", run_id="r1", kind="start"), t)
    hb = threading.Thread(target=w._heartbeat_loop, daemon=True)
    hb.start()
    deadline = __import__("time").time() + 5
    while not fenced and __import__("time").time() < deadline:
        __import__("time").sleep(0.05)
    w._stop.set()
    gate.set()
    assert fenced == ["j1"]


def test_an_approve_job_without_an_answer_never_approves() -> None:
    import inspect

    from aicorp.runtime import worker_cli

    assert 'args.get("approved", False)' in inspect.getsource(worker_cli.Worker._dispatch)
