"""RunController: what the API routes call. FROZEN (Phase 0); stream S1 implements it in
api/runner.py.

Company calls are synchronous and long (they run the graph until the next interrupt or
the end), so the controller runs each action in a background thread and returns at once.
The UI follows progress through the event stream, never through return values.

Rules:
- One action at a time per run (start / approve / say). A second one while the first is
  running raises Busy (HTTP 409). kill never waits for that lock: it engages the kill
  switch (store + in-memory) and the running action stops at its next gate check.
- Each action builds its own Services + Company like the CLI does
  (aicorp.cli.services_for(settings, fake=..., skip_planning=..., demo=...)): start uses
  skip_planning=False, approve/say use skip_planning=True. Fake mode and demo are fixed per
  server (`aicorp serve --fake --demo content`).
- A crash inside an action is logged; Company already ends the run as failed, which
  emits run.failed, so the UI sees it.
"""

from __future__ import annotations

from typing import Any, Protocol

from aicorp.api.schemas import (
    ApproveRequest,
    ReviewRequest,
    RunSummary,
    SayRequest,
    StartRunRequest,
)
from aicorp.errors import AicorpError


class Busy(AicorpError):
    """An action is already running for this run (HTTP 409)."""


class WrongState(AicorpError):
    """The run is not in a state that accepts this action (HTTP 409)."""


class RunController(Protocol):
    def start(self, req: StartRunRequest) -> str:
        """Pick a run id, start Company.start(goal, run_id=...) in the background, return
        the id as soon as the run row exists (run.started emitted)."""
        ...

    def approve(self, run_id: str, req: ApproveRequest) -> None:
        """Background Company.approve, then (like the CLI) stop at the first meeting seat.
        NotFound / WrongState (not awaiting approval) / Busy."""
        ...

    def say(self, run_id: str, req: SayRequest) -> None:
        """Background Company.respond(run_id, {"say": text} or {"skip": True}); with
        skip_meetings, keep answering later meeting seats with skip until the run ends or
        waits on something else. NotFound / WrongState (no meeting seat waiting) / Busy."""
        ...

    def message(self, run_id: str, text: str) -> None:
        """Put a memo from the owner in the CEO's inbox (the dispatcher gives the CEO a
        turn to read it). NotFound / WrongState (the run is not working, or has no CEO)."""
        ...

    def review(self, run_id: str, req: ReviewRequest) -> None:
        """Work modes: answer a version_review / tasks_review. WrongState otherwise."""
        ...

    def add_tasks(self, run_id: str, text: str) -> None:
        """Work modes: new tasks for a tasks run. WrongState for other runs."""
        ...

    def tasks(self, run_id: str) -> list[dict[str, Any]]:
        """Work modes: the derived task board."""
        ...

    def factory(self, run_id: str) -> dict[str, Any]:
        """Software factory: the panel (pool, task cards, totals)."""
        ...

    def resume(self, run_id: str) -> None:
        """Continue an interrupted run (RunSummary.interrupted) from its checkpoint in the
        background, like `aicorp resume`. NotFound / WrongState (not interrupted) / Busy."""
        ...

    def kill(self, run_id: str, reason: str) -> None:
        """Engage the kill switch now (idempotent). NotFound. A run that already ended is
        left as is (no error)."""
        ...

    def summaries(self) -> list[RunSummary]: ...

    def summary(self, run_id: str) -> RunSummary:
        """NotFound for an unknown run."""
        ...

    def busy(self, run_id: str) -> bool: ...

    def wait_idle(self, run_id: str, timeout_s: float = 30.0) -> bool:
        """Block until no action runs for run_id (tests). True if idle in time."""
        ...
