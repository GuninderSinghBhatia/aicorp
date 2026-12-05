"""Cloud stack: fixes from the final review (ledger "Final:" lines)."""

from __future__ import annotations

import asyncio
import time

import pytest

from aicorp.config import Settings, load_model_choices
from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM


def _settings(tmp_path, **kw) -> Settings:
    s = Settings(home=tmp_path / "home", **kw)
    s.ensure_dirs()
    return s


def _store(tmp_path):
    from aicorp.bus.store import SqliteStore
    from aicorp.models.run import Run

    store = SqliteStore(tmp_path / "events.db")
    run = store.create_run(Run(goal="g", company_budget_usd=1.0))
    return store, run.id


# I1: a re-claimed review job answers only the prompt it was made for.
def test_review_job_action_on_reclaim(tmp_path):
    from aicorp.runtime.queue import Job
    from aicorp.runtime.worker_cli import review_action

    store, rid = _store(tmp_path)
    first = store.events.emit(rid, EventType.HUMAN_INTERRUPT, SYSTEM,
                              payload={"kind": "version_review"})
    job = Job(run_id=rid, kind="review", args={"answer": {"continue": True},
                                               "interrupt_seq": first.seq})
    assert review_action(store, job) == "answer"
    # The first worker answered it, the run went on to the next version's review, then
    # the worker died before finishing the job: the re-claim must not answer the new one.
    store.events.emit(rid, EventType.HUMAN_REPLY, "owner", payload={})
    store.events.emit(rid, EventType.HUMAN_INTERRUPT, SYSTEM,
                      payload={"kind": "version_review"})
    reclaimed = job.model_copy(update={"attempts": 2})
    assert review_action(store, reclaimed) == "continue"
    # Answered and still working (no prompt waiting): continue too.
    store.events.emit(rid, EventType.HUMAN_REPLY, "owner", payload={})
    assert review_action(store, reclaimed) == "continue"
    # A first attempt with nothing waiting is stale.
    assert review_action(store, job.model_copy(update={"attempts": 1})) == "stale"


def test_review_job_carries_the_prompt_it_answers(tmp_path):
    from aicorp.api.queue_runner import QueueRunController
    from aicorp.api.schemas import ReviewRequest
    from aicorp.models.run import Run

    settings = _settings(tmp_path, mode="cloud")
    ctl = QueueRunController(settings, fake=True, start_wait_s=0.0)
    store = ctl.services.store
    run = store.create_run(Run(goal="g", company_budget_usd=1.0))
    store.set_run_status(run.id, "running", actor_id=SYSTEM)
    ev = store.events.emit(run.id, EventType.HUMAN_INTERRUPT, SYSTEM,
                           payload={"kind": "version_review"})
    ctl.review(run.id, ReviewRequest(action="continue"))
    [job] = ctl.queue.list(run_id=run.id)
    assert job.kind == "review" and job.args["interrupt_seq"] == ev.seq


# I2: a publish whose event never commits must not make streams hammer the database.
def test_stream_does_not_spin_on_an_uncommitted_publish(tmp_path, monkeypatch):
    fakeredis = pytest.importorskip("fakeredis")
    from aicorp.api.app import event_stream
    from aicorp.bus import live as live_mod

    srv = fakeredis.FakeServer()
    monkeypatch.setattr(live_mod, "_redis_from_url",
                        lambda url: fakeredis.FakeRedis(server=srv, decode_responses=True))
    live = live_mod.open_live(_settings(tmp_path, redis_url="redis://fake/0"))
    store, rid = _store(tmp_path)
    live._seen(rid, 10_000)  # published, then rolled back: never in the log
    calls = 0
    real = store.events.query

    def counting(*a, **k):
        nonlocal calls
        calls += 1
        return real(*a, **k)

    monkeypatch.setattr(store.events, "query", counting)

    async def run_for(seconds: float) -> None:
        agen = event_stream(store, rid, 0, 0.25, live=live)
        deadline = time.monotonic() + seconds
        try:
            while time.monotonic() < deadline:
                try:
                    await asyncio.wait_for(agen.__anext__(), deadline - time.monotonic())
                except TimeoutError:
                    break
        finally:
            await agen.aclose()

    asyncio.run(run_for(1.5))
    assert calls < 10, f"{calls} event-log reads in 1.5 s"


# I3: model choices made in the cloud UI reach workers; plan models are refused there.
def test_cloud_set_models_refuses_plan_models(tmp_path):
    from aicorp import account
    from aicorp.api.queue_runner import PLAN_MESSAGE

    settings = _settings(tmp_path, mode="cloud")
    with pytest.raises(ValueError, match="desktop app"):
        account.set_models(settings, {"default": "claude-plan:claude-opus-5-5"}, None)
    assert "claude-plan" not in str(load_model_choices(settings.home))
    assert PLAN_MESSAGE.startswith("the Claude plan")


def test_worker_reads_model_choices_per_job(tmp_path):
    from aicorp.config import save_model_choices
    from aicorp.runtime.worker_cli import Worker

    settings = _settings(tmp_path)
    worker = Worker(settings, worker_id="w", fake=False)
    save_model_choices(settings.home, {"role_models": {"builder": "anthropic:claude-haiku-5-5"}})
    fresh = worker._job_settings()
    assert fresh.role_models["builder"] == "anthropic:claude-haiku-5-5"
    assert settings.role_models.get("builder") != "anthropic:claude-haiku-5-5"


def test_worker_with_plan_seats_keeps_running_in_cloud(tmp_path, capsys):
    import argparse

    from aicorp.runtime.worker_cli import EXIT_OK, cmd_worker

    settings = _settings(tmp_path, mode="cloud")
    settings.role_models["builder"] = "claude-plan:claude-opus-5-5"
    code = cmd_worker(argparse.Namespace(parallel=1, fake=False, once=True, demo=None),
                      settings)
    assert code == EXIT_OK  # it runs (and fails only the jobs it gets), no crash loop
    assert "desktop app" in capsys.readouterr().err
