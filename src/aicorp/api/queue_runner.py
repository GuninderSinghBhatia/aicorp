"""Cloud server mode (docs/cloud.md): the API hands every run action to the job queue.

`AICORP_MODE=cloud` makes `aicorp serve` use QueueRunController instead of
ThreadRunController. It keeps the thread controller's checks and reads (state checks,
summaries, the task board, kill) but never runs a graph in the API process: start,
approve, say, review and resume become jobs on the durable queue (runtime/queue.py), and
`aicorp worker` processes (containers in docker/compose.yaml) run them. So a run keeps
going when the browser is closed or the API restarts, and API replicas can come and go.

Cloud mode rules (owner decisions 2026-12-06):
- Postgres (AICORP_DATABASE_URL) and an API token (AICORP_API_TOKEN) are required; the
  server refuses to start without them, with one line saying which is missing.
- The Claude plan and ChatGPT plan logins are personal and desktop-only: a run start
  with such a seat gets HTTP 400 (PLAN_MESSAGE). Workers refuse them too.
- A real run needs ANTHROPIC_API_KEY (KEY_MESSAGE); the fake model (AICORP_FAKE=1) runs
  without one, for the demo.
- A run start carries a request id (the UI sends a UUID): the same id twice starts one
  run, whichever API replica gets it (unique index on jobs.request_id).
"""

from __future__ import annotations

import logging
import os
import time
from typing import TYPE_CHECKING, Any

from aicorp.api.contracts import Busy
from aicorp.api.runner import ThreadRunController
from aicorp.errors import AicorpError, NotFound
from aicorp.models.org import new_id

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable

    from aicorp.api.schemas import StartRunRequest
    from aicorp.config import Settings
    from aicorp.runtime.company import Company

_log = logging.getLogger(__name__)

PLAN_MESSAGE = ("the Claude plan and ChatGPT plan logins work only in the desktop app; "
                "cloud runs need an API key model")
KEY_MESSAGE = "cloud runs need an Anthropic API key: set ANTHROPIC_API_KEY in .env"
FOLDER_MESSAGE = ("cloud runs work in the workers' workspace volume; a folder on your "
                  "computer works only in the desktop app")
QUEUE_START_WAIT_S = 5.0  # how long start() waits for a worker to create the run row


class CloudConfigError(AicorpError):
    """Cloud mode is missing a required setting (the server does not start)."""


def check_cloud_settings(settings: Settings) -> None:
    """Raise CloudConfigError (one line) unless cloud mode has Postgres and an API token."""
    from aicorp.bus.factory import is_postgres

    if not is_postgres(settings):
        raise CloudConfigError("cloud mode needs Postgres: set AICORP_DATABASE_URL to a "
                               "postgresql:// URL")
    if not (settings.api_token or "").strip():
        raise CloudConfigError("cloud mode needs an API token: set AICORP_API_TOKEN")


def plan_models(settings: Settings) -> list[str]:
    """Seats (and the fallback) on a plan login: claude-plan: or chatgpt:."""
    from aicorp.config import is_plan_billed

    models = [*settings.role_models.values(), settings.fallback_model or ""]
    return sorted({m for m in models if m and is_plan_billed(m)})


def needs_anthropic_key(settings: Settings) -> bool:
    models = [*settings.role_models.values(), settings.fallback_model or ""]
    return any(m.startswith("anthropic:") for m in models)


def start_problem(settings: Settings, *, fake: bool) -> str | None:
    """Why a cloud run cannot start (HTTP 400), or None."""
    if fake:
        return None
    if plan_models(settings):
        return PLAN_MESSAGE
    if needs_anthropic_key(settings) and not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        return KEY_MESSAGE
    return None


def env_fake() -> bool:
    """AICORP_FAKE=1: the compose stack's demo switch (same as --fake)."""
    return os.environ.get("AICORP_FAKE", "").strip().lower() in ("1", "true", "yes", "on")


class QueueRunController(ThreadRunController):
    """RunController for cloud mode: actions become queue jobs; reads come from the store."""

    def __init__(self, settings: Settings, *, fake: bool = False, demo: str | None = None,
                 start_wait_s: float = QUEUE_START_WAIT_S) -> None:
        super().__init__(settings, fake=fake, demo=demo)
        from aicorp.runtime.queue import SqlJobQueue

        self.queue = SqlJobQueue(self.services.store)
        self.start_wait_s = start_wait_s

    def _notify(self) -> None:
        live = getattr(self.services, "live", None)
        if live is not None:
            live.notify_job()

    def _submit(self, run_id: str, kind: str, args: dict[str, Any], *,
                request_id: str | None = None) -> Any:
        from aicorp.runtime.queue import Job

        job = self.queue.submit(Job(run_id=run_id, kind=kind, args=args,  # type: ignore[arg-type]
                                    request_id=request_id))
        self._notify()
        _log.info("cloud: queued %s job %s for run %s", kind, job.id, job.run_id,
                  extra={"run_id": job.run_id})
        return job

    # ---- actions ----------------------------------------------------------------------

    def start(self, req: StartRunRequest) -> str:
        if req.folder is not None:
            raise AicorpError(FOLDER_MESSAGE)
        template = req.template or ("auto" if self.fake and self.demo == "content"
                                    else "code_company")
        job = self._submit(new_id(), "start", {
            "goal": req.goal, "budget_usd": req.budget_usd, "template": template,
            "mode": req.mode, "style": req.style, "folder": None,
        }, request_id=req.request_id or new_id())
        run_id = job.run_id
        deadline = time.monotonic() + self.start_wait_s
        while time.monotonic() < deadline:  # a worker usually creates the run at once
            try:
                self.services.store.get_run(run_id)
                break
            except NotFound:
                time.sleep(0.05)
        return run_id

    def _reserve(self, run_id: str) -> None:
        if self.queue.pending(run_id):
            raise Busy(f"an action is already queued or running for run {run_id}")
        super()._reserve(run_id)

    def _launch(self, run_id: str, action: str, body: Callable[[Company], Any], *,
                skip_planning: bool, mode: tuple[str, str] | None = None,
                demo: str | None = None, job: tuple[str, dict[str, Any]] | None = None
                ) -> threading.Thread:
        try:
            if job is None:  # every action the API offers has a job form
                raise AicorpError(f"{action} is not available in cloud mode")
            self._submit(run_id, job[0], job[1])
        finally:
            with self._lock:
                self._active.pop(run_id, None)  # the queue now says whether the run is busy
        return None  # type: ignore[return-value]

    # ---- reads ------------------------------------------------------------------------

    def busy(self, run_id: str) -> bool:
        return super().busy(run_id) or self.queue.pending(run_id)

    def wait_idle(self, run_id: str, timeout_s: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while self.busy(run_id):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        return True

    def workers(self) -> int:
        return self.queue.workers_seen()


__all__ = ["FOLDER_MESSAGE", "KEY_MESSAGE", "PLAN_MESSAGE", "CloudConfigError",
           "QueueRunController", "check_cloud_settings", "env_fake", "plan_models",
           "start_problem"]
