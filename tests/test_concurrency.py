"""V6 acceptance check: "multiple concurrent runs do not share state or budgets".

Several fake runs go through the queue at the same time, driven by two workers (threads in
one process, or two separate worker processes), and we prove that:
- each run's spend stays under its OWN cap (three runs each finish under a cap that their
  combined spend exceeds; a fourth with a tiny cap fails on its own budget alone);
- ledger rows, agents, memos and events never mix run ids;
- each run's hash chain verifies (`aicorp audit`);
- a kill on one run does not affect the others;
- two worker processes never claim the same job.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from aicorp import cli
from aicorp.bus.hashchain import verify
from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL
from aicorp.models.events import EventType
from aicorp.runtime.queue import Job, open_queue, run_worker
from aicorp.runtime.worker_cli import submit_run

JOIN_S = 90.0


@pytest.fixture
def env(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("AICORP_HOME", str(settings.home))
    monkeypatch.setenv("AICORP_SANDBOX", "subprocess")
    monkeypatch.setenv("AICORP_MEETINGS", "")
    monkeypatch.delenv("AICORP_DATABASE_URL", raising=False)
    return settings


def _workers(settings: Settings, names: Sequence[str], *, parallel: int = 2
             ) -> list[threading.Thread]:
    threads = [threading.Thread(
        target=run_worker, args=(settings,), name=f"test-{n}",
        kwargs={"worker_id": n, "once": True, "fake": True, "demo": "todo",
                "poll_s": 0.05, "max_parallel": parallel}) for n in names]
    for t in threads:
        t.start()
    return threads


def _join(threads: Sequence[threading.Thread]) -> None:
    for t in threads:
        t.join(JOIN_S)
        assert not t.is_alive(), f"{t.name} did not finish"


def _offline(settings: Settings) -> Any:
    return cli.offline_services(settings.model_copy(deep=True))


def _assert_isolated(settings: Settings, run_ids: Sequence[str]) -> None:
    """Rows of every kind carry their own run id and never point into another run."""
    services = _offline(settings)
    store = services.store
    try:
        db = store.db
        # Ledger rows, memos and events that name an agent of a DIFFERENT run.
        assert db.fetchone(
            "SELECT COUNT(*) AS n FROM ledger l JOIN agents a ON a.id = l.agent_id "
            "WHERE a.run_id <> l.run_id")["n"] == 0
        assert db.fetchone(
            "SELECT COUNT(*) AS n FROM memos m JOIN agents a "
            "ON a.id = m.from_id OR a.id = m.to_id WHERE a.run_id <> m.run_id")["n"] == 0
        assert db.fetchone(
            "SELECT COUNT(*) AS n FROM events e JOIN agents a "
            "ON a.id = e.actor_id OR a.id = e.target_id WHERE a.run_id <> e.run_id")["n"] == 0
        assert db.fetchone(
            "SELECT COUNT(*) AS n FROM artifacts r JOIN agents a ON a.id = r.author_id "
            "WHERE a.run_id <> r.run_id")["n"] == 0
        # Every ledger row is charged to a real agent of its own run.
        assert db.fetchone(
            "SELECT COUNT(*) AS n FROM ledger l WHERE NOT EXISTS "
            "(SELECT 1 FROM agents a WHERE a.id = l.agent_id AND a.run_id = l.run_id)"
        )["n"] == 0
        agent_ids: dict[str, set[str]] = {}
        workspaces: set[str] = set()
        for run_id in run_ids:
            agents = store.list_agents(run_id)
            assert agents and all(a.run_id == run_id for a in agents)
            agent_ids[run_id] = {a.id for a in agents}
            assert all(m.run_id == run_id for m in store.list_memos(run_id))
            events = store.events.query(run_id)
            assert events and all(e.run_id == run_id and e.company_id == run_id
                                  for e in events)
            ok, bad, reason = verify(events, store.events.hashes(run_id))
            assert ok, (run_id, bad, reason)
            # Job events of this run name only this run's jobs.
            jobs = {j.id for j in open_queue_list(settings, run_id)}
            for e in events:
                if e.type in (EventType.JOB_QUEUED, EventType.JOB_CLAIMED,
                              EventType.JOB_DONE):
                    assert e.payload["job_id"] in jobs
            workspaces.add(str(services.workspaces.get(run_id).root))
        all_ids = [i for ids in agent_ids.values() for i in ids]
        assert len(all_ids) == len(set(all_ids))  # no agent belongs to two runs
        assert len(workspaces) == len(run_ids)
    finally:
        store.close()
    for run_id in run_ids:
        assert cli.main(["audit", run_id]) == 0


def open_queue_list(settings: Settings, run_id: str | None = None) -> list[Job]:
    q = open_queue(settings)
    try:
        return q.list(run_id=run_id)
    finally:
        q.close()  # type: ignore[attr-defined]


def _assert_one_job_at_a_time(settings: Settings, run_id: str) -> None:
    """Per run: job.claimed / job.done strictly alternate (never two jobs in progress)."""
    services = _offline(settings)
    try:
        events = services.store.events.query(
            run_id, types=[EventType.JOB_CLAIMED, EventType.JOB_DONE])
    finally:
        services.store.close()
    kinds = [str(e.type) for e in events]
    assert kinds == ["job.claimed", "job.done"] * (len(kinds) // 2), kinds


# ---- threads in one process ------------------------------------------------------------


def test_concurrent_runs_keep_their_own_budgets_and_state(env: Settings) -> None:
    # $0.16 is just enough for the scripted demo on its own ($0.12 is not), so a run that
    # saw another run's spend or reservations would fail; $0.02 is never enough.
    caps = {"a": 0.16, "b": 0.16, "c": 0.16, "tiny": 0.02}
    runs = {name: submit_run(env, DEMO_GOAL, budget_usd=cap, approve=True)[0]
            for name, cap in caps.items()}
    t0 = time.monotonic()
    _join(_workers(env, ["worker-1", "worker-2"], parallel=2))
    assert time.monotonic() - t0 < JOIN_S

    services = _offline(env)
    try:
        store = services.store
        status = {n: store.get_run(r) for n, r in runs.items()}
        spent = {n: store.run_spent(r) for n, r in runs.items()}
        charged = {n: sum(e.cost_usd for e in store.events.query(
            r, types=[EventType.BUDGET_CHARGED])) for n, r in runs.items()}
    finally:
        services.store.close()
    for name in ("a", "b", "c"):
        assert status[name].status == "finished", (name, status[name].failure_reason)
    # Identical runs under identical caps spend exactly the same, each on its own ledger.
    assert spent["a"] == pytest.approx(spent["b"]) == pytest.approx(spent["c"])
    for name in caps:
        assert spent[name] == pytest.approx(charged[name])
    # The tiny run stopped on its own cap; the others never saw its budget trouble.
    assert status["tiny"].status == "failed"
    assert "budget" in (status["tiny"].failure_reason or "")
    for name, cap in caps.items():
        assert spent[name] <= cap + 1e-9, (name, spent[name], cap)
        assert spent[name] > 0 or name == "tiny"

    jobs = open_queue_list(env)
    assert len(jobs) == 8
    assert all(j.attempts == 1 and j.status in ("done", "failed") for j in jobs)
    assert {j.worker_id for j in jobs} == {"worker-1", "worker-2"}
    for run_id in runs.values():
        _assert_one_job_at_a_time(env, run_id)
    _assert_isolated(env, list(runs.values()))


class _SlowLLM:
    """Delays each call of one run so a kill can land mid-run."""

    def __init__(self, inner: Any, slow_run: str, delay_s: float) -> None:
        self.inner, self.slow_run, self.delay_s = inner, slow_run, delay_s

    def call(self, agent: Any, messages: Any, tools: Any) -> Any:
        if agent.run_id == self.slow_run:
            time.sleep(self.delay_s)
        return self.inner.call(agent, messages, tools)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def test_kill_on_one_run_does_not_touch_the_others(env: Settings,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    runs = [submit_run(env, DEMO_GOAL, budget_usd=1.0, approve=True)[0] for _ in range(3)]
    victim = runs[1]
    real = cli.services_for

    def slow_services(*args: Any, **kwargs: Any) -> Any:
        services = real(*args, **kwargs)
        services.llm = _SlowLLM(services.llm, victim, 0.15)
        return services

    monkeypatch.setattr(cli, "services_for", slow_services)
    threads = _workers(env, ["worker-1", "worker-2"], parallel=2)

    watcher = _offline(env)
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:  # wait until the victim is mid-build
            events = watcher.store.events.query(victim, types=[EventType.ORG_APPROVED,
                                                               EventType.LLM_CALL])
            types = [str(e.type) for e in events]
            if "org.approved" in types and types[types.index("org.approved"):].count(
                    "llm.call") >= 2:
                break
            time.sleep(0.05)
        else:
            pytest.fail("the victim run never got going")
        assert cli.main(["kill", victim, "--reason", "owner pressed kill"]) == 0
        _join(threads)

        store = watcher.store
        killed = store.get_run(victim)
        assert killed.status == "halted" and killed.failure_reason == "killswitch"
        last = open_queue_list(env, victim)[-1]
        assert last.kind == "approve" and last.status == "failed"
        assert "halted" in (last.error or "")
        for run_id in runs:
            if run_id == victim:
                continue
            run = store.get_run(run_id)
            assert run.status == "finished" and not run.killed, run.failure_reason
            types = [str(e.type) for e in store.events.query(run_id)]
            assert "killswitch.engaged" not in types
        # The kill stops the victim's spend: at most the calls already in flight finish.
        events = store.events.query(victim)
        engaged = next(e.seq for e in events if e.type == EventType.KILLSWITCH_ENGAGED)
        after = [e for e in events if e.seq > engaged and e.type == EventType.LLM_CALL
                 and not e.payload.get("error")]
        assert len(after) <= 4
        assert store.run_spent(victim) <= killed.company_budget_usd
    finally:
        watcher.store.close()
    _assert_isolated(env, runs)


# ---- separate worker processes ---------------------------------------------------------


def _proc_env(settings: Settings) -> dict[str, str]:
    env = dict(os.environ)
    env.update({"AICORP_HOME": str(settings.home), "AICORP_SANDBOX": "subprocess",
                "AICORP_MEETINGS": "", "PYTHONIOENCODING": "utf-8"})
    env.pop("AICORP_DATABASE_URL", None)
    return env


def test_two_worker_processes_never_double_claim(env: Settings) -> None:
    runs = [submit_run(env, DEMO_GOAL, budget_usd=1.0, approve=True)[0] for _ in range(4)]
    code = "from aicorp.cli import main; raise SystemExit(main())"
    procs = [subprocess.Popen(
        [sys.executable, "-c", code, "worker", "--once", "--fake", "--parallel", "1"],
        env=_proc_env(env), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace") for _ in range(2)]
    outs = []
    for p in procs:
        out, err = p.communicate(timeout=JOIN_S)
        assert p.returncode == 0, err[-2000:]
        outs.append(out)
    assert sum(int(o.split("worker ran ")[1].split()[0]) for o in outs) == 8

    jobs = open_queue_list(env)
    assert len(jobs) == 8 and all(j.status == "done" and j.attempts == 1 for j in jobs)
    assert len({j.worker_id for j in jobs}) == 2  # both processes did work
    services = _offline(env)
    try:
        claims = Counter(
            e.payload["job_id"] for r in runs
            for e in services.store.events.query(r, types=[EventType.JOB_CLAIMED]))
        assert set(claims) == {j.id for j in jobs} and set(claims.values()) == {1}
        for r in runs:
            assert services.store.get_run(r).status == "finished"
    finally:
        services.store.close()
    for r in runs:
        _assert_one_job_at_a_time(env, r)
    _assert_isolated(env, runs)


_CLAIMER = """
import sys
from aicorp.config import Settings
from aicorp.runtime.queue import open_queue
q = open_queue(Settings.from_env())
name = sys.argv[1]
while True:
    job = q.claim(name, lease_s=60)
    if job is None:
        break
    print(job.id, flush=True)
    q.finish(job.id, name, ok=True)
q.close()
"""


def test_claims_from_many_processes_are_atomic(env: Settings, tmp_path: Path) -> None:
    q = open_queue(env)
    try:
        ids = {q.submit(Job(run_id=f"run-{i % 30}", kind="start")).id for i in range(90)}
    finally:
        q.close()  # type: ignore[attr-defined]
    script = tmp_path / "claimer.py"
    script.write_text(_CLAIMER, encoding="utf-8")
    procs = [subprocess.Popen([sys.executable, str(script), f"p{n}"], env=_proc_env(env),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for n in range(3)]
    claimed: list[str] = []
    for p in procs:
        out, err = p.communicate(timeout=JOIN_S)
        assert p.returncode == 0, err[-2000:]
        claimed += out.split()
    assert Counter(claimed).most_common(1)[0][1] == 1
    assert set(claimed) == ids
    jobs = open_queue_list(env)
    assert all(j.status == "done" and j.attempts == 1 for j in jobs)
    # Jobs of one run ran one after another, in submit order.
    for i in range(30):
        _assert_one_job_at_a_time(env, f"run-{i}")
