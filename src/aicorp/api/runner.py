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
    BudgetRequest,
    RunSummary,
    SayRequest,
    StartRunRequest,
)
from aicorp.errors import AicorpError, NotFound
from aicorp.models.events import EventType
from aicorp.models.org import new_id

if TYPE_CHECKING:
    from aicorp.config import Settings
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


def waiting_prompt_kind(services: Services, run_id: str) -> str | None:
    """Kind of the owner prompt the run waits on ("org_approval", "meeting",
    "budget_topup"), from the event log; None when it waits on nothing or has ended."""
    if services.store.get_run(run_id).status in TERMINAL_STATUSES:
        return None
    events = services.store.events.query(
        run_id, types=[EventType.HUMAN_INTERRUPT, EventType.HUMAN_REPLY])
    if not events or events[-1].type != EventType.HUMAN_INTERRUPT:
        return None
    return str(events[-1].payload.get("kind") or "")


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

    def _company(self, *, skip_planning: bool) -> Company:
        from aicorp.cli import services_for
        from aicorp.runtime.company import Company

        # services_for mutates settings (fake models, demo meeting triggers): give each
        # action its own copy so concurrent runs never see each other's changes.
        settings = self.settings.model_copy(deep=True)
        services = services_for(settings, fake=self.fake, skip_planning=skip_planning,
                                demo=self.demo)
        return Company(services)

    def _reserve(self, run_id: str) -> None:
        """Take the run's action slot (caller holds self._lock)."""
        if run_id in self._active:
            raise Busy(f"an action is already running for run {run_id}")
        self._active[run_id] = None  # reserved; the thread is set by _launch

    def _launch(self, run_id: str, action: str, body: Callable[[Company], Any], *,
                skip_planning: bool) -> threading.Thread:
        """Run body(company) in a background thread; the slot is already reserved."""

        def target() -> None:
            company: Company | None = None
            try:
                company = self._company(skip_planning=skip_planning)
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
                              run_id=run_id),
            skip_planning=False)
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
                     skip_planning=True)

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

        self._launch(run_id, "say", body, skip_planning=True)

    def budget(self, run_id: str, req: BudgetRequest) -> None:
        from aicorp.governance.topup import MAX_RUN_BUDGET_USD

        with self._lock:
            run = self.services.store.get_run(run_id)  # NotFound
            self._reserve(run_id)
            problem = None
            if waiting_prompt_kind(self.services, run_id) != "budget_topup":
                problem = f"run {run_id} is not waiting for a budget decision"
            elif not req.stop and req.add_usd is None:
                problem = "give add_usd (dollars to add) or stop=true"
            elif not req.stop and run.company_budget_usd + (req.add_usd or 0) > MAX_RUN_BUDGET_USD:
                problem = (f"a run's budget can be at most ${MAX_RUN_BUDGET_USD:.0f}; this run "
                           f"has ${run.company_budget_usd:.2f}")
            if problem:
                self._active.pop(run_id, None)
                raise WrongState(problem)
        answer: dict[str, Any] = ({"stop": True} if req.stop
                                  else {"add_usd": float(req.add_usd or 0)})
        _log.info("api budget run %s (%s)", run_id,
                  "stop" if req.stop else f"add ${req.add_usd:.2f}", extra={"run_id": run_id})
        self._launch(run_id, "budget", lambda c: c.respond(run_id, answer), skip_planning=True)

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

    def summary(self, run_id: str) -> RunSummary:
        store = self.services.store
        run = store.get_run(run_id)  # NotFound
        started = store.events.query(run_id, types=[EventType.RUN_STARTED], limit=1)
        return RunSummary(
            run_id=run.id,
            goal=run.goal,
            template=run.template,
            status=run.status,
            killed=run.killed,
            cap_usd=run.company_budget_usd,
            spent_usd=store.run_spent(run_id),
            created_at=started[0].ts if started else run.created_at,
            busy=self.busy(run_id),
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
