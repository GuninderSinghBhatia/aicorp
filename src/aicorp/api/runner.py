"""ThreadRunController: the default RunController (api/contracts.py).

Each action (start / approve / say) runs in its own daemon thread with its own Services +
Company, built exactly like the CLI does (aicorp.cli.services_for). One action at a time
per run; kill never takes that lock. Reads (summaries, kill, state checks) go through one
offline Services (aicorp.cli.offline_services: never builds a provider client).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from aicorp.api.contracts import Busy, WrongState
from aicorp.api.schemas import (
    ApproveRequest,
    ReviewRequest,
    RunSummary,
    SayRequest,
    StartRunRequest,
)
from aicorp.errors import AicorpError, NotFound
from aicorp.models.events import EventType
from aicorp.models.org import new_id

if TYPE_CHECKING:
    from aicorp.config import Settings
    from aicorp.models.run import Run
    from aicorp.runtime.company import Company
    from aicorp.services import Services

_log = logging.getLogger(__name__)

TERMINAL_STATUSES = ("finished", "failed", "halted")
START_WAIT_S = 30.0  # how long start() waits for the run row (run.started) to exist


def owner_prompt_waiting(services: Services, run_id: str) -> bool:
    """True when the run is parked on the owner: its latest human.interrupt (org approval
    or a meeting seat) has no human.reply after it. Read from the event log, so it also
    holds for runs driven by another process (e.g. the CLI)."""
    events = services.store.events.query(
        run_id, types=[EventType.HUMAN_INTERRUPT, EventType.HUMAN_REPLY])
    return bool(events) and events[-1].type == EventType.HUMAN_INTERRUPT


def meeting_seat_waiting(services: Services, run_id: str) -> bool:
    """True when the run's latest owner prompt is an unanswered meeting seat (read from the
    event log: the last human.interrupt/human.reply is a human.interrupt of kind meeting)."""
    run = services.store.get_run(run_id)
    if run.status in TERMINAL_STATUSES:
        return False
    events = services.store.events.query(
        run_id, types=[EventType.HUMAN_INTERRUPT, EventType.HUMAN_REPLY])
    if not events:
        return False
    last = events[-1]
    return last.type == EventType.HUMAN_INTERRUPT and last.payload.get("kind") == "meeting"


def review_waiting(services: Services, run_id: str) -> str | None:
    """"version_review", "tasks_review" or "merge_approval" when the run's latest owner
    prompt is one of those and is unanswered; else None."""
    events = services.store.events.query(
        run_id, types=[EventType.HUMAN_INTERRUPT, EventType.HUMAN_REPLY])
    if not events or events[-1].type != EventType.HUMAN_INTERRUPT:
        return None
    kind = events[-1].payload.get("kind")
    return kind if kind in ("version_review", "tasks_review", "merge_approval") else None


def waiting_interrupt_seq(services: Services, run_id: str) -> int | None:
    """Seq of the run's unanswered human.interrupt (the owner prompt now waiting), or None."""
    events = services.store.events.query(
        run_id, types=[EventType.HUMAN_INTERRUPT, EventType.HUMAN_REPLY])
    if not events or events[-1].type != EventType.HUMAN_INTERRUPT:
        return None
    return events[-1].seq


class ThreadRunController:
    def __init__(self, settings: Settings, *, fake: bool = False,
                 demo: str | None = None) -> None:
        from aicorp.cli import offline_services

        self.settings = settings
        self.fake = fake
        self.demo = demo or "todo"
        self.services = offline_services(settings)
        self._lock = threading.Lock()
        self._active: dict[str, threading.Thread | None] = {}
        # run_id -> Services of the running action, so kill also flips its in-memory flag.
        self._action_services: dict[str, Services] = {}

    # ---- helpers ------------------------------------------------------------------

    def _company(self, *, skip_planning: bool, mode: str = "project",
                 style: str = "one_shot", demo: str | None = None) -> Company:
        from aicorp.cli import services_for
        from aicorp.runtime.company import Company

        # services_for mutates settings (fake models, demo meeting triggers): give each
        # action its own copy so concurrent runs never see each other's changes.
        settings = self.settings.model_copy(deep=True)
        services = services_for(settings, fake=self.fake, skip_planning=skip_planning,
                                demo=demo or self.demo, mode=mode, style=style)
        return Company(services)

    def _mode_of(self, run_id: str) -> tuple[str, str]:
        from aicorp.runtime import modes

        wm = modes.work_mode(self.services, run_id)
        return wm.mode, wm.style

    def _reserve(self, run_id: str) -> None:
        """Take the run's action slot (caller holds self._lock)."""
        if run_id in self._active:
            raise Busy(f"an action is already running for run {run_id}")
        self._active[run_id] = None  # reserved; the thread is set by _launch

    def _launch(self, run_id: str, action: str, body: Callable[[Company], Any], *,
                skip_planning: bool, mode: tuple[str, str] | None = None,
                demo: str | None = None, job: tuple[str, dict[str, Any]] | None = None
                ) -> threading.Thread:
        """Run body(company) in a background thread; the slot is already reserved.
        job: the same action as a queue job (kind, args); the cloud controller
        (api/queue_runner.py) submits that instead of running body here."""

        def target() -> None:
            company: Company | None = None
            try:
                m, s = mode if mode is not None else self._mode_of(run_id)
                company = self._company(skip_planning=skip_planning, mode=m, style=s, demo=demo)
                with self._lock:
                    self._action_services[run_id] = company.services
                body(company)
            except Exception:  # noqa: BLE001 - logged; Company already ends the run failed
                _log.exception("api action %s crashed for run %s", action, run_id,
                               extra={"run_id": run_id})
                self._ensure_terminal_on_crash(run_id, company)
            finally:
                if company is not None:
                    self._close(company)
                with self._lock:
                    self._active.pop(run_id, None)
                    self._action_services.pop(run_id, None)
                # A kill that arrived while this action ran but after its last gate check
                # (e.g. the graph had just reached an interrupt) must still end the run.
                self._halt_if_killed(run_id)

        thread = threading.Thread(target=target, name=f"aicorp-{action}-{run_id}",
                                  daemon=True)
        with self._lock:
            self._active[run_id] = thread
        thread.start()
        return thread

    def _ensure_terminal_on_crash(self, run_id: str, company: Company | None) -> None:
        """Company._invoke already ends a crashed graph as failed; this covers a crash
        outside it (e.g. building services) so the run never stays non-terminal."""
        try:
            run = self.services.store.get_run(run_id)
        except NotFound:
            return
        if run.status in TERMINAL_STATUSES or run.status == "awaiting_approval":
            return
        try:
            from aicorp.runtime.run_ops import end_run

            end_run(company.services if company else self.services, run_id, "failed",
                    "runtime_error:api_action")
        except Exception:  # noqa: BLE001
            _log.exception("could not mark run %s failed", run_id, extra={"run_id": run_id})

    @staticmethod
    def _close(company: Company) -> None:
        for closer in (company.close, getattr(company.services.store, "close", None)):
            if closer is None:
                continue
            try:
                closer()
            except Exception:  # noqa: BLE001 - closing is best effort
                _log.debug("close failed", exc_info=True)

    # ---- actions ------------------------------------------------------------------

    def start(self, req: StartRunRequest) -> str:
        run_id = new_id()
        template = req.template or ("auto" if self.fake and self.demo == "content"
                                    else "code_company")
        with self._lock:
            self._reserve(run_id)
        thread = self._launch(
            run_id, "start",
            lambda c: c.start(req.goal, budget_usd=req.budget_usd, template=template,
                              run_id=run_id, mode=req.mode, style=req.style,
                              folder=req.folder.model_dump() if req.folder else None),
            skip_planning=False, mode=(req.mode, req.style))
        deadline = time.monotonic() + START_WAIT_S
        while time.monotonic() < deadline:
            try:
                self.services.store.get_run(run_id)
                break
            except NotFound:
                if not thread.is_alive():
                    break
                time.sleep(0.01)
        else:
            _log.warning("run %s: no run row after %.0fs", run_id, START_WAIT_S,
                         extra={"run_id": run_id})
        try:
            self.services.store.get_run(run_id)
        except NotFound as exc:
            if thread.is_alive():
                # Still building services: the run will appear; the client knows its id and
                # follows it on the stream instead of losing a run that goes on to spend.
                return run_id
            raise AicorpError(f"run {run_id} could not be started (see the server log)") from exc
        _log.info("api start run %s (template %s)", run_id, template,
                  extra={"run_id": run_id})
        return run_id

    def approve(self, run_id: str, req: ApproveRequest) -> None:
        with self._lock:
            run = self.services.store.get_run(run_id)  # NotFound
            self._reserve(run_id)
            if run.status != "awaiting_approval":
                self._active.pop(run_id, None)
                raise WrongState(f"run {run_id} is not awaiting approval (status: {run.status})")
        _log.info("api approve run %s (approved=%s)", run_id, req.approved,
                  extra={"run_id": run_id})
        # Like `aicorp approve` without a TTY: stop at the first meeting seat.
        self._launch(run_id, "approve",
                     lambda c: c.approve(run_id, approved=req.approved, note=req.note),
                     skip_planning=True,
                     job=("approve", {"approved": req.approved, "note": req.note}))

    def say(self, run_id: str, req: SayRequest) -> None:
        with self._lock:
            self.services.store.get_run(run_id)  # NotFound
            self._reserve(run_id)
            if not meeting_seat_waiting(self.services, run_id):
                self._active.pop(run_id, None)
                raise WrongState(f"run {run_id} is not waiting in a meeting")
        text = (req.text or "").strip()
        answer: dict[str, Any] = {"skip": True} if req.skip or not text else {"say": text}
        _log.info("api say run %s (source=%s, %s)", run_id, req.source,
                  "skip" if "skip" in answer else "said", extra={"run_id": run_id})

        def body(company: Company) -> None:
            report = company.respond(run_id, answer)
            while (req.skip_meetings and report.pending is not None
                   and report.pending.get("kind") == "meeting"):
                report = company.respond(run_id, {"skip": True})

        self._launch(run_id, "say", body, skip_planning=True,
                     job=("say", {**answer, "skip_meetings": req.skip_meetings}))

    def resume(self, run_id: str) -> None:
        from aicorp.runtime import resume

        with self._lock:
            run = self.services.store.get_run(run_id)  # NotFound
            self._reserve(run_id)
            if not self._interrupted(run, busy=False):
                self._active.pop(run_id, None)
                raise WrongState(f"run {run_id} was not interrupted (status: {run.status}"
                                 f"{', killed' if run.killed else ''})")
        _log.info("api resume run %s", run_id, extra={"run_id": run_id})
        # A fake run continues the scripted demo it was started with (as `aicorp resume`).
        demo = resume.demo_for(run) if self.fake else None
        self._launch(run_id, "resume",
                     lambda c: resume.continue_run(c, run, fake=self.fake),
                     skip_planning=False, demo=demo, job=("resume", {}))

    def message(self, run_id: str, text: str) -> None:
        from aicorp.models.memos import Memo
        from aicorp.models.org import OWNER

        store = self.services.store
        run = store.get_run(run_id)  # NotFound
        if run.status != "running" or run.killed:
            hint = ("approve the org first" if run.status == "awaiting_approval"
                    else "start a new project instead" if run.status in TERMINAL_STATUSES
                    else "wait until the team is working")
            raise WrongState(f"run {run_id} is not working (status: {run.status}): {hint}")
        ceo = next((a for a in store.list_agents(run_id)
                    if a.role == "ceo" and a.status != "retired"), None)
        if ceo is None:
            raise WrongState(f"run {run_id} has no CEO to message")
        store.send_memo(Memo(run_id=run_id, kind="task", from_id=OWNER, to_id=ceo.id,
                             subject="Message from the owner (your client)", body=text))
        _log.info("api message to the CEO of run %s", run_id, extra={"run_id": run_id})

    def review(self, run_id: str, req: ReviewRequest) -> None:
        """Answer the run's version_review, tasks_review or merge_approval checkpoint. A
        merge answer while the team still works is recorded at once (no checkpoint)."""
        if req.action == "merge" and review_waiting(self.services, run_id) != "merge_approval":
            from aicorp.runtime import factory

            run = self.services.store.get_run(run_id)  # NotFound
            if run.status in TERMINAL_STATUSES:
                raise WrongState(f"run {run_id} is not working (status: {run.status})")
            try:
                factory.decide_merge(self.services, run_id, req.task_id, approve=req.approve,
                                     note=req.note)
            except ValueError as exc:
                raise WrongState(str(exc)) from None
            return
        with self._lock:
            run = self.services.store.get_run(run_id)  # NotFound
            self._reserve(run_id)
            kind = review_waiting(self.services, run_id)
            ok = {"version_review": ("continue", "stop"), "tasks_review": ("add", "finish"),
                  "merge_approval": ("merge",)}
            if run.status in TERMINAL_STATUSES or kind is None or req.action not in ok[kind]:
                self._active.pop(run_id, None)
                what = kind.replace("_", " ") if kind else "no review"
                raise WrongState(f"run {run_id} is not waiting for that answer ({what})")
            if req.action == "add" and not req.text.strip():
                self._active.pop(run_id, None)
                raise WrongState("give the new tasks to add")
        answer: dict[str, Any] = {
            "continue": {"continue": True, "note": req.note},
            "stop": {"continue": False},
            "add": {"add": req.text.strip()},
            "finish": {"finish": True},
            "merge": {"task_id": req.task_id, "approve": req.approve, "note": req.note},
        }[req.action]
        _log.info("api review run %s: %s", run_id, req.action, extra={"run_id": run_id})
        self._launch(run_id, "review", lambda c: c.respond(run_id, answer),
                     skip_planning=True,
                     job=("review", {"answer": answer,
                                     "interrupt_seq": waiting_interrupt_seq(self.services,
                                                                            run_id)}))

    def add_tasks(self, run_id: str, text: str) -> None:
        """Tasks mode: new tasks while the team works (a memo the CEO turns into tasks), or
        at the tasks review (same as answering it with "add")."""
        from aicorp.models.memos import Memo
        from aicorp.models.org import OWNER
        from aicorp.runtime.graph import new_tasks_body

        store = self.services.store
        run = store.get_run(run_id)  # NotFound
        if self._mode_of(run_id)[0] != "tasks":
            raise WrongState(f"run {run_id} is not a tasks run")
        if review_waiting(self.services, run_id) == "tasks_review" and not self.busy(run_id):
            self.review(run_id, ReviewRequest(action="add", text=text))
            return
        if run.status != "running" or run.killed:
            raise WrongState(f"run {run_id} is not working (status: {run.status})")
        ceo = next((a for a in store.list_agents(run_id)
                    if a.role == "ceo" and a.status != "retired"), None)
        if ceo is None:
            raise WrongState(f"run {run_id} has no CEO")
        store.send_memo(Memo(run_id=run_id, kind="task", from_id=OWNER, to_id=ceo.id,
                             subject="New tasks from the owner", body=new_tasks_body(text)))

    def tasks(self, run_id: str) -> list[dict[str, Any]]:
        from aicorp.runtime import tasks as tasks_mod

        self.services.store.get_run(run_id)  # NotFound
        return [t.model_dump() for t in tasks_mod.board(self.services, run_id)]

    def factory(self, run_id: str) -> dict[str, Any]:
        from aicorp.runtime import factory

        self.services.store.get_run(run_id)  # NotFound
        return factory.view(self.services, run_id)

    def kill(self, run_id: str, reason: str) -> None:
        run = self.services.store.get_run(run_id)  # NotFound
        if run.status in TERMINAL_STATUSES:
            return
        # Never takes the action lock for long: only to read the running action's services.
        self.services.killswitch.engage(run_id, actor_id="owner", reason=reason)
        with self._lock:
            active = self._action_services.get(run_id)
        if active is not None:
            # Same DB flag (set_killed is idempotent, no second event); flips the running
            # action's in-memory mirror so its next gate check halts without a DB read.
            try:
                active.killswitch.engage(run_id, actor_id="owner", reason=reason)
            except Exception:  # noqa: BLE001 - the DB flag is already set
                _log.exception("in-memory kill for run %s failed", run_id,
                               extra={"run_id": run_id})
        else:
            # No action is running: the run is parked at an interrupt (org approval or a
            # meeting seat) and no gate check will ever come, so end it as halted now.
            self._halt_if_killed(run_id)
        _log.info("api kill run %s: %s", run_id, reason, extra={"run_id": run_id})

    def _halt_if_killed(self, run_id: str) -> None:
        """Killed + non-terminal + no action running -> end the run as halted (emits
        run.failed with status halted, reason killswitch). Idempotent; never raises."""
        try:
            with self._lock:
                if run_id in self._active:
                    return  # the running action halts at its next gate check
            run = self.services.store.get_run(run_id)
            if not run.killed or run.status in TERMINAL_STATUSES:
                return
            if not owner_prompt_waiting(self.services, run_id):
                # Mid-work in another process (e.g. the CLI): its next gate check halts it.
                return
            from aicorp.runtime.run_ops import end_run

            end_run(self.services, run_id, "halted", "killswitch", actor_id="owner")
        except Exception:  # noqa: BLE001 - kill already engaged; log and move on
            _log.exception("could not halt killed run %s", run_id, extra={"run_id": run_id})

    # ---- reads --------------------------------------------------------------------

    def _interrupted(self, run: Run, *, busy: bool) -> bool:
        """Cut off mid-work: planning/running, not killed, no action running here and not
        parked on the owner (org approval or a meeting seat)."""
        return (run.status in ("planning", "running") and not run.killed and not busy
                and not owner_prompt_waiting(self.services, run.id)
                and not meeting_seat_waiting(self.services, run.id))

    def summary(self, run_id: str) -> RunSummary:
        store = self.services.store
        run = store.get_run(run_id)  # NotFound
        started = store.events.query(run_id, types=[EventType.RUN_STARTED], limit=1)
        busy = self.busy(run_id)
        return RunSummary(
            run_id=run.id,
            goal=run.goal,
            template=run.template,
            status=run.status,
            killed=run.killed,
            cap_usd=run.company_budget_usd,
            spent_usd=store.run_spent(run_id),
            created_at=started[0].ts if started else run.created_at,
            busy=busy,
            interrupted=self._interrupted(run, busy=busy),
            mode=self._mode_of(run_id)[0],
            style=self._mode_of(run_id)[1],
        )

    def summaries(self) -> list[RunSummary]:
        rows = [self.summary(r.id) for r in self.services.store.list_runs()]
        return sorted(rows, key=lambda r: (r.created_at is not None, r.created_at),
                      reverse=True)

    def busy(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._active

    def wait_idle(self, run_id: str, timeout_s: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while True:
            with self._lock:
                if run_id not in self._active:
                    return True
                thread = self._active[run_id]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if thread is None or not thread.is_alive():
                time.sleep(min(0.01, remaining))  # reserved but not launched / finishing
            else:
                thread.join(min(remaining, 0.5))
