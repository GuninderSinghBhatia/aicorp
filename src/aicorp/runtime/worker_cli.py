"""`aicorp submit | worker | jobs` and the worker loop behind them (V6 S1).

A Worker claims jobs from the queue (runtime/queue.py) and runs each in its own thread with
its own Settings copy, Services and Company, built exactly like the CLI and the API do
(aicorp.cli.services_for), so concurrent runs never share in-memory state, budget
reservations or kill-switch mirrors. Shared reads and the queue itself go through one
offline Services (never builds a provider client).

Kill switch: a job whose run is killed is not run (job.done ok=false, "run killed"); a run
killed while one of its jobs runs halts at its next gate check (the gate reads the DB
flag); and a killed run left parked at an owner prompt is ended as halted, like the API
controller does. Kills are per run: other runs' jobs carry on.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from aicorp.errors import NotFound
from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM, new_id
from aicorp.runtime.queue import Job, LeaseLost, SqlJobQueue, open_queue

if TYPE_CHECKING:
    from aicorp.config import Settings
    from aicorp.runtime.company import Company, RunReport
    from aicorp.services import Services

_log = logging.getLogger(__name__)

TERMINAL = ("finished", "failed", "halted")
WORKER_BEAT_S = 15.0  # how often an idle worker tells the queue it is alive (cloud health)


def review_action(store: Any, job: Job) -> str:
    """What a `review` job does: "answer" the owner prompt it was made for; "continue" a
    re-claimed job whose prompt was already answered (its worker died afterwards; never
    give the old answer to a newer prompt); "stale" for a first attempt with nothing to
    answer."""
    events = store.events.query(job.run_id,
                                types=[EventType.HUMAN_INTERRUPT, EventType.HUMAN_REPLY])
    waiting = (events[-1].seq if events and events[-1].type == EventType.HUMAN_INTERRUPT
               else None)
    want = job.args.get("interrupt_seq")
    if waiting is not None and (want is None or int(want) == waiting):
        return "answer"
    return "continue" if job.attempts > 1 else "stale"


def cloud_refusal(settings: Settings, *, fake: bool) -> str | None:
    """Cloud mode never runs a seat on the Claude plan or ChatGPT plan login (the API
    refuses such a start too; this covers a model change after the job was queued)."""
    if getattr(settings, "mode", "desktop") != "cloud" or fake:
        return None
    from aicorp.api.queue_runner import PLAN_MESSAGE, plan_models

    return PLAN_MESSAGE if plan_models(settings) else None
EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2


# ---- worker -----------------------------------------------------------------------------


class Worker:
    def __init__(self, settings: Settings, *, worker_id: str, fake: bool = False,
                 demo: str = "todo", max_parallel: int = 4,
                 lease_s: float = 300.0,
                 on_lease_lost: Callable[[Job], None] | None = None) -> None:
        if max_parallel < 1:
            raise ValueError("max_parallel must be at least 1")
        self.settings = settings
        self.worker_id = worker_id
        self.fake = fake
        self.demo = demo or "todo"
        self.max_parallel = max_parallel
        self.lease_s = lease_s
        # Fencing: called (from the heartbeat thread) when a job's lease was lost, i.e.
        # another worker may now drive that run. The thread running the job cannot be
        # stopped without ending the run in the database, so `aicorp worker` exits the
        # whole process (the lost jobs resume from their checkpoints elsewhere).
        self.on_lease_lost = on_lease_lost
        self._lock = threading.Lock()
        self._active: dict[str, tuple[Job, threading.Thread]] = {}  # job id -> (job, thread)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self.services: Services | None = None
        self.queue: SqlJobQueue | None = None

    # ---- loop -------------------------------------------------------------------------

    def run(self, *, once: bool = False, poll_s: float = 1.0) -> int:
        from aicorp.cli import offline_services

        self.services = offline_services(self.settings.model_copy(deep=True))
        self.queue = SqlJobQueue(self.services.store)
        _use_private_tmp(self.settings)
        beat = threading.Thread(target=self._heartbeat_loop, daemon=True,
                                name=f"aicorp-heartbeat-{self.worker_id}")
        beat.start()
        live = getattr(self.services, "live", None)
        if live is not None and live.active:  # cloud stack: wake on a Redis job token
            threading.Thread(target=self._wake_loop, args=(live,), daemon=True,
                             name=f"aicorp-wake-{self.worker_id}").start()
        ran = 0
        last_beat = 0.0
        _log.info("worker %s started (parallel %d, once=%s)", self.worker_id,
                  self.max_parallel, once)
        try:
            while not self._stop.is_set():
                self._wake.clear()
                if time.monotonic() - last_beat >= WORKER_BEAT_S:
                    last_beat = time.monotonic()
                    self._beat()
                self._reap()
                claimed = 0
                while self._slots() > 0:
                    job = self.queue.claim(self.worker_id, lease_s=self.lease_s)
                    if job is None:
                        break
                    claimed += 1
                    ran += 1
                    self._launch(job)
                if once and claimed == 0 and not self._busy():
                    break
                self._wake.wait(poll_s)
        except KeyboardInterrupt:
            _log.warning("worker %s interrupted; waiting for running jobs", self.worker_id)
        finally:
            self._stop.set()
            self._join_all()
            beat.join(timeout=5)
            _release_private_tmp()
            store = self.services.store
            close = getattr(store, "close", None)
            if callable(close):
                close()
        _log.info("worker %s stopped after %d jobs", self.worker_id, ran)
        return ran

    def _slots(self) -> int:
        with self._lock:
            return self.max_parallel - len(self._active)

    def _busy(self) -> bool:
        with self._lock:
            return bool(self._active)

    def _reap(self) -> None:
        with self._lock:
            for job_id in [j for j, (_, t) in self._active.items() if not t.is_alive()]:
                self._active.pop(job_id, None)

    def _join_all(self) -> None:
        while True:
            with self._lock:
                threads = [t for _, t in self._active.values()]
            if not threads:
                return
            for t in threads:
                t.join()
            self._reap()

    def _launch(self, job: Job) -> None:
        thread = threading.Thread(target=self._execute, args=(job,), daemon=True,
                                  name=f"aicorp-job-{job.kind}-{job.run_id}")
        with self._lock:
            self._active[job.id] = (job, thread)
        thread.start()

    def _beat(self) -> None:
        try:
            assert self.queue is not None
            self.queue.beat_worker(self.worker_id)
        except Exception:  # noqa: BLE001 - health only
            _log.debug("worker beat failed", exc_info=True)

    def _wake_loop(self, live: Any) -> None:
        while not self._stop.is_set():
            if live.wait_job(1.0):
                self._wake.set()

    def _heartbeat_loop(self) -> None:
        interval = max(min(self.lease_s / 3.0, 30.0), 0.05)
        while not self._stop.wait(interval):
            with self._lock:
                jobs = [job for job, t in self._active.values() if t.is_alive()]
            for job in jobs:
                try:
                    assert self.queue is not None
                    self.queue.heartbeat(job.id, self.worker_id)
                except LeaseLost:
                    _log.error("worker %s lost the lease on job %s (run %s)",
                               self.worker_id, job.id, job.run_id,
                               extra={"run_id": job.run_id})
                    if self.on_lease_lost is not None:
                        self.on_lease_lost(job)
                except Exception:  # noqa: BLE001 - a missed beat is retried next tick
                    _log.debug("heartbeat failed for job %s", job.id, exc_info=True)

    # ---- one job ----------------------------------------------------------------------

    def _company(self, *, skip_planning: bool, mode: str = "project",
                 style: str = "one_shot", demo: str | None = None) -> Company:
        from aicorp.cli import services_for
        from aicorp.runtime.company import Company

        # services_for mutates settings (fake models, demo meeting triggers): each job gets
        # its own deep copy so concurrent runs never see each other's changes.
        settings = self._job_settings()
        return Company(services_for(settings, fake=self.fake, skip_planning=skip_planning,
                                    demo=demo or self.demo, mode=mode, style=style))

    def _job_settings(self) -> Settings:
        """A copy of the settings with the owner's current model choices (models.json in
        the shared home), so a change made in the UI reaches the next job, not only a
        restarted worker."""
        from aicorp.config import apply_model_choices, load_model_choices

        settings = self.settings.model_copy(deep=True)
        try:
            apply_model_choices(settings, load_model_choices(settings.home))
        except Exception:  # noqa: BLE001 - keep the startup choices
            _log.warning("could not read the model choices; using the startup ones")
        return settings

    def _work_mode(self, job: Job, run: Any) -> tuple[str, str]:
        if run is None:  # a start job carries the mode the owner picked
            return (str(job.args.get("mode") or "project"),
                    str(job.args.get("style") or "one_shot"))
        from aicorp.runtime import modes

        assert self.services is not None
        wm = modes.work_mode(self.services, job.run_id)
        return wm.mode, wm.style

    def _execute(self, job: Job) -> None:
        assert self.services is not None and self.queue is not None
        store = self.services.store
        company: Company | None = None
        ok, error = False, "not run"
        try:
            run = _get_run(store, job.run_id)
            refused = cloud_refusal(self._job_settings(), fake=self.fake)
            if refused is not None:
                ok, error = False, refused
                if run is not None:
                    self._ensure_terminal_on_crash(job.run_id, None)
            elif run is not None and store.is_killed(job.run_id):
                ok, error = False, "run killed"
            elif run is not None and run.status in TERMINAL:
                ok, error = False, f"run already ended (status: {run.status})"
            elif run is None and job.kind != "start":
                ok, error = False, f"unknown run {job.run_id}"
            else:
                # Like the CLI: approve/say skip the scripted planning replies. A job that
                # will continue a run from its checkpoint uses the full script, which
                # resume fast-forwards past the replies already played.
                from aicorp.api.runner import owner_prompt_waiting

                continuing = run is not None and job.attempts > 1 and not \
                    owner_prompt_waiting(self.services, job.run_id)
                skip_planning = job.kind not in ("start", "resume") and not continuing
                mode, style = self._work_mode(job, run)
                demo = None
                if job.kind == "resume" and self.fake and run is not None:
                    from aicorp.runtime.resume import demo_for

                    demo = demo_for(run)  # a fake run continues the demo it started with
                company = self._company(skip_planning=skip_planning, mode=mode, style=style,
                                        demo=demo)
                ok, error = self._dispatch(company, job, run)
        except Exception as exc:  # noqa: BLE001 - recorded on job.done; the run is ended
            _log.exception("job %s (%s) crashed for run %s", job.id, job.kind, job.run_id,
                           extra={"run_id": job.run_id})
            ok, error = False, f"{type(exc).__name__}: {exc}"[:500]
            self._ensure_terminal_on_crash(job.run_id, company)
        finally:
            if company is not None:
                _close(company)
            self._halt_if_killed(job.run_id)
            try:
                self.queue.finish(job.id, self.worker_id, ok=ok, error=error if not ok else None)
            except LeaseLost:
                _log.warning("job %s finished after its lease was lost; result dropped",
                             job.id, extra={"run_id": job.run_id})
            except Exception:  # noqa: BLE001
                _log.exception("could not finish job %s", job.id, extra={"run_id": job.run_id})
            self._wake.set()

    def _dispatch(self, company: Company, job: Job, run: Any) -> tuple[bool, str | None]:
        run_id = job.run_id
        args = job.args
        if job.kind == "start":
            if run is None:
                company.start(str(args.get("goal") or ""),
                              budget_usd=args.get("budget_usd"),
                              template=str(args.get("template") or "code_company"),
                              run_id=run_id, folder=args.get("folder") or None,
                              mode=str(args.get("mode") or "project"),
                              style=str(args.get("style") or "one_shot"))
            else:  # re-claimed after a worker died: the run exists, continue it
                self._continue(company, run_id)
        elif job.kind == "approve":
            pending = company.report(run_id).pending
            if pending is not None and pending.get("kind") == "org_approval":
                report = company.approve(run_id, approved=bool(args.get("approved", False)),
                                         note=str(args.get("note") or ""))
            elif job.attempts > 1:
                self._continue(company, run_id)
                report = company.report(run_id)
            else:
                return False, f"run {run_id} is not awaiting approval (status: {run.status})"
            if args.get("skip_meetings"):
                _skip_meetings(company, report)
        elif job.kind == "say":
            pending = company.report(run_id).pending
            if pending is not None and pending.get("kind") == "meeting":
                answer: dict[str, Any] = ({"skip": True} if args.get("skip")
                                          or not str(args.get("say") or "").strip()
                                          else {"say": str(args["say"])})
                report = company.respond(run_id, answer)
            elif job.attempts > 1:
                self._continue(company, run_id)
                report = company.report(run_id)
            else:
                return False, f"run {run_id} is not waiting in a meeting"
            if args.get("skip_meetings"):
                _skip_meetings(company, report)
        elif job.kind == "review":  # cloud mode: a version / tasks / merge review answer
            action = review_action(company.services.store, job)
            if action == "answer":
                report = company.respond(run_id, dict(args.get("answer") or {}))
            elif action == "continue":  # re-claimed: the answer was given, carry on
                self._continue(company, run_id)
            else:
                return False, f"run {run_id} is not waiting for that review"
        elif job.kind == "resume":  # cloud mode: continue an interrupted run
            from aicorp.runtime.resume import continue_run

            continue_run(company, company.services.store.get_run(run_id), fake=self.fake)
        else:  # pragma: no cover - submit validates kinds
            return False, f"unknown job kind {job.kind!r}"
        final = company.services.store.get_run(run_id)
        if final.status in ("failed", "halted"):
            return False, f"run {final.status}: {final.failure_reason}"
        return True, None

    def _continue(self, company: Company, run_id: str) -> None:
        """A job re-claimed after its worker died: drive the run on from its checkpoint
        (V5 resume). A run parked at an owner prompt stays parked; one that died before its
        first checkpoint cannot continue and is ended as failed."""
        from aicorp.runtime.graph import graph_config
        from aicorp.runtime.resume import _clear_stale_git_lock, fast_forward_fake
        from aicorp.runtime.run_ops import end_run

        services = company.services
        run = services.store.get_run(run_id)
        if run.status in TERMINAL:
            return
        snap = company.graph.get_state(graph_config(services, run_id))
        if snap.interrupts:
            return
        if not snap.next:
            end_run(services, run_id, "failed", "worker_lost_before_checkpoint")
            return
        _clear_stale_git_lock(services, run_id)
        replayed = fast_forward_fake(services.llm, services, run_id, snap) if self.fake else {}
        services.store.events.emit(
            run_id, EventType.RUN_RESUMED, SYSTEM,
            payload={
                "from_status": run.status,
                "checkpoint_id": (snap.config.get("configurable") or {}).get("checkpoint_id"),
                "next": sorted(set(snap.next)),
                "superstep": (snap.values or {}).get("superstep", 0),
                "fake": self.fake,
                "skipped_script_items": replayed if self.fake else None,
                "worker_id": self.worker_id,
            },
        )
        company._invoke(None, run_id)

    def _ensure_terminal_on_crash(self, run_id: str, company: Company | None) -> None:
        """Company already ends a crashed graph as failed; this covers a crash outside it
        (e.g. building services) so a started run never stays non-terminal."""
        assert self.services is not None
        try:
            run = self.services.store.get_run(run_id)
        except NotFound:
            return
        if run.status in TERMINAL or run.status == "awaiting_approval":
            return
        try:
            from aicorp.runtime.run_ops import end_run

            end_run(company.services if company else self.services, run_id, "failed",
                    "runtime_error:worker_job")
        except Exception:  # noqa: BLE001
            _log.exception("could not mark run %s failed", run_id, extra={"run_id": run_id})

    def _halt_if_killed(self, run_id: str) -> None:
        """Killed + non-terminal + parked at an owner prompt -> end as halted (no gate check
        will ever come for it). Never raises."""
        assert self.services is not None
        try:
            from aicorp.api.runner import owner_prompt_waiting
            from aicorp.runtime.run_ops import end_run

            run = self.services.store.get_run(run_id)
            if not run.killed or run.status in TERMINAL:
                return
            if not owner_prompt_waiting(self.services, run_id):
                return
            end_run(self.services, run_id, "halted", "killswitch", actor_id="owner")
        except NotFound:
            return
        except Exception:  # noqa: BLE001
            _log.exception("could not halt killed run %s", run_id, extra={"run_id": run_id})


# ---- private temp dir -------------------------------------------------------------------
#
# Shared-state fix found by the V6 concurrency test: on Windows, pytest (run by the tester
# and run_tests) walks EVERY ancestor directory of its targets and lstat()s each sibling
# entry (_pytest.main: samefile_nofollow fallback). tools/test_runner and evals create and
# delete aicorp-pt-* / aicorp-junit-* dirs in tempfile.gettempdir(); when AICORP_HOME sits
# under that dir, one run's cleanup makes another concurrent run's collection fail with
# FileNotFoundError (a false FAILED verdict). A worker therefore points the tempfile module
# at <home>/tmp, which is never an ancestor of a workspace or tester dir, while it runs.
# The root cause is in a frozen file: see docs/change-requests.md (V6 S1).

_TMP_LOCK = threading.Lock()
_TMP_USERS = 0
_TMP_PREV: str | None = None


def _use_private_tmp(settings: Settings) -> None:
    import tempfile

    global _TMP_USERS, _TMP_PREV
    with _TMP_LOCK:
        if _TMP_USERS == 0:
            _TMP_PREV = tempfile.tempdir
            private = settings.home / "tmp"
            try:
                private.mkdir(parents=True, exist_ok=True)
                tempfile.tempdir = str(private)
            except OSError:
                _log.warning("cannot create %s; keeping the system temp dir", private)
        _TMP_USERS += 1


def _release_private_tmp() -> None:
    import tempfile

    global _TMP_USERS, _TMP_PREV
    with _TMP_LOCK:
        if _TMP_USERS == 0:
            return
        _TMP_USERS -= 1
        if _TMP_USERS == 0:
            tempfile.tempdir = _TMP_PREV
            _TMP_PREV = None


def _get_run(store: Any, run_id: str) -> Any:
    try:
        return store.get_run(run_id)
    except NotFound:
        return None


def _skip_meetings(company: Company, report: RunReport) -> RunReport:
    while report.pending is not None and report.pending.get("kind") == "meeting":
        report = company.respond(report.run_id, {"skip": True})
    return report


def _close(company: Company) -> None:
    for closer in (company.close, getattr(company.services.store, "close", None)):
        if closer is None:
            continue
        try:
            closer()
        except Exception:  # noqa: BLE001 - closing is best effort
            _log.debug("close failed", exc_info=True)


# ---- CLI --------------------------------------------------------------------------------


def _out(line: str = "") -> None:
    print(line, flush=True)


def _err(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def submit_run(settings: Settings, goal: str, *, budget_usd: float | None = None,
               template: str = "code_company", approve: bool = False,
               run_id: str | None = None,
               folder: dict[str, Any] | None = None) -> tuple[str, list[Job]]:
    """Queue a start job (and, with approve=True, an approve job that becomes ready once
    the start job has finished). Returns (run id, jobs)."""
    run_id = run_id or new_id()
    queue = open_queue(settings)
    try:
        jobs = [queue.submit(Job(run_id=run_id, kind="start",
                                 args={"goal": goal, "budget_usd": budget_usd,
                                       "template": template, "folder": folder}))]
        if approve:
            jobs.append(queue.submit(Job(run_id=run_id, kind="approve",
                                         args={"approved": True,
                                               "note": "approved with submit --yes",
                                               "skip_meetings": True})))
    finally:
        queue.close()  # type: ignore[attr-defined]
    notify_workers(settings)
    return run_id, jobs


def notify_workers(settings: Settings) -> None:
    """Cloud stack: wake idle workers now instead of at their next poll. No-op without
    Redis; never raises."""
    from aicorp.bus.live import open_live

    live = open_live(settings)
    try:
        live.notify_job()
    finally:
        live.close()


def cmd_submit(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.api.schemas import MAX_BUDGET_USD

    goal = str(args.goal or "").strip()
    if not goal:
        _err("submit: the goal must not be empty")
        return EXIT_USAGE
    if args.budget is not None and not (0 < args.budget <= MAX_BUDGET_USD):
        _err(f"--budget must be a positive number of US dollars, at most {MAX_BUDGET_USD:g}")
        return EXIT_USAGE
    run_id, jobs = submit_run(settings, goal, budget_usd=args.budget,
                              template=args.template or "code_company", approve=args.yes)
    _out(f"run_id: {run_id}")
    for job in jobs:
        _out(f"queued {job.kind} job {job.id}")
    _out("Start a worker to run it:  aicorp worker   (aicorp jobs --run "
         f"{run_id} shows progress)")
    if not args.yes:
        _out("After planning, approve the org chart with:  aicorp approve "
             f"{run_id}")
    return EXIT_OK


def _exit_on_lease_lost(job: Job) -> None:
    """Fence a worker whose lease was lost (suspended machine, long stall): stop driving
    every run now. Exit code 75 (EX_TEMPFAIL): start the worker again."""
    import os

    _err(f"lease lost on job {job.id} (run {job.run_id}): another worker may have taken "
         "it; this worker stops. Start it again.")
    os._exit(75)


def cmd_worker(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.api.queue_runner import env_fake

    from aicorp.runtime.queue import run_worker

    if args.parallel < 1:
        _err("--parallel must be at least 1")
        return EXIT_USAGE
    from aicorp import claude_plan

    if args.parallel > 1 and not (args.fake or env_fake()) and claude_plan.uses_plan(settings):
        _err("some seats use your Claude plan (personal use, one run at a time): start the "
             "worker with --parallel 1, or move those seats to Console / API models")
        return EXIT_USAGE
    fake = bool(args.fake) or env_fake()
    if not fake and (refused := cloud_refusal(settings, fake=False)):
        # Keep running (a restart loop would stall other runs); each job fails with this.
        _err(f"warning: {refused}. Jobs fail until those seats use API key models.")
    ran = run_worker(settings, once=args.once, fake=fake, demo=args.demo,
                     max_parallel=args.parallel, on_lease_lost=_exit_on_lease_lost)
    _out(f"worker ran {ran} job(s)")
    return EXIT_OK


def cmd_jobs(args: argparse.Namespace, settings: Settings) -> int:
    queue = open_queue(settings)
    try:
        jobs = queue.list(run_id=args.run)
    finally:
        queue.close()  # type: ignore[attr-defined]
    if args.json:
        _out(json.dumps([j.model_dump(mode="json") for j in jobs]))
        return EXIT_OK
    if not jobs:
        _out("No jobs." if args.run is None else f"No jobs for run {args.run}.")
        return EXIT_OK
    rows = [("job", "run", "kind", "status", "tries", "worker", "error")]
    rows += [(j.id, j.run_id, j.kind, j.status, str(j.attempts), j.worker_id or "-",
              (j.error or "")[:60]) for j in jobs]
    widths = [max(len(r[i]) for r in rows) for i in range(6)]
    for r in rows:
        _out("  ".join(f"{r[i]:<{widths[i]}}" for i in range(6)) + f"  {r[6]}".rstrip())
    return EXIT_OK


__all__ = ["Worker", "cmd_jobs", "cmd_submit", "cmd_worker", "submit_run"]
