"""FastAPI app factory. Signature FROZEN (Phase 0); stream S1 implements.

create_app wires the routes listed in aicorp/api/__init__.py, includes
aicorp.api.voice.router (stream S3) and serves src/aicorp/ui as static files at /
(index.html at /). Tests build it with a settings whose home is a tmp dir and fake=True.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from aicorp.api.contracts import Busy, WrongState
from aicorp.api.schemas import (
    ActionAccepted,
    ApproveRequest,
    KillRequest,
    MessageRequest,
    RunSummary,
    ReviewRequest,
    SayRequest,
    StartRunRequest,
    TasksRequest,
)
from aicorp.desktop import is_desktop
from aicorp.errors import AicorpError, NotFound
from aicorp.meetings import rooms
from aicorp.models.events import Event
from aicorp.models.org import AgentSpec
from aicorp.models.persona import Persona

if TYPE_CHECKING:
    from aicorp.api.contracts import RunController
    from aicorp.bus.contracts import Store
    from aicorp.config import Settings

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
SSE_PING_S = 15.0
SSE_END_QUIET_S = 1.0  # no new events for this long after the terminal event -> end

TERMINAL_STATUSES = ("finished", "failed", "halted")


def sse_frame(event: str, data: str, event_id: int | None = None) -> str:
    """One SSE message (docs/event-stream.md 1): optional id, event name, one data line."""
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {data}\n\n"


def event_json(event: Event) -> dict[str, Any]:
    return event.model_dump(mode="json")


def _resume_seq(after_seq: int, last_event_id: str | None) -> int:
    """Last-Event-ID (sent by a reconnecting EventSource) wins over after_seq."""
    if last_event_id:
        try:
            return max(0, int(last_event_id.strip()))
        except ValueError:
            pass
    return max(0, after_seq)


LIVE_POLL_S = 2.0  # SSE fallback poll while Redis wake-ups are on


async def event_stream(store: Store, run_id: str, after_seq: int,
                       poll_interval_s: float,
                       busy: Callable[[str], bool] | None = None,
                       shape: Callable[[Event], Event] | None = None,
                       live: Any = None) -> AsyncIterator[str]:
    """Yield SSE frames for the run's events after after_seq, in seq order; ping while idle;
    `end` once the run is over and its terminal event (run.finished / run.failed) has been
    sent. A few events (e.g. the final hr.report) follow the terminal event while the
    action finishes, so the stream keeps draining until busy(run_id) is False and a poll
    comes back empty. DB reads run in a worker thread so the event loop never blocks.
    live (cloud stack, bus/live.py): between polls the stream waits on a Redis wake-up
    instead of sleeping; it still re-reads the store by seq, so it cannot skip or repeat."""
    last = after_seq
    last_sent = time.monotonic()
    last_event_at = 0.0  # a stream opened on an already-ended run may end right away
    while True:
        batch = await asyncio.to_thread(store.events.query, run_id, after_seq=last)
        for event in batch:
            last = event.seq or last
            shown = shape(event) if shape is not None else event
            yield sse_frame(str(event.type), json.dumps(event_json(shown)), last)
        if batch:
            last_sent = last_event_at = time.monotonic()
            continue  # drain everything already written before deciding to end
        run = await asyncio.to_thread(store.get_run, run_id)
        quiet = time.monotonic() - last_event_at >= SSE_END_QUIET_S
        # busy() only knows this server's actions; the quiet period also covers a run
        # driven by another process, whose last events (final hr.report, a late
        # budget.charged) follow the terminal event.
        if (run.status in TERMINAL_STATUSES and quiet
                and not (busy is not None and busy(run_id))):
            # The action is over, so nothing else is coming; one last drain closes the race
            # between the empty poll above and the action's final writes.
            rest = await asyncio.to_thread(store.events.query, run_id, after_seq=last)
            if not rest:
                yield sse_frame("end", json.dumps({"status": run.status}))
                return
            continue
        if time.monotonic() - last_sent >= SSE_PING_S:
            yield sse_frame("ping", "{}")
            last_sent = time.monotonic()
        if live is not None:
            # With Redis the wake-up does the work; the poll only covers a lost message
            # (or an event whose transaction committed after its publish).
            wait_s = max(poll_interval_s, LIVE_POLL_S) if live.active else poll_interval_s
            # Wait for a publish newer than any already seen: one whose event is not (yet,
            # or ever) in the log must not wake the stream again and again.
            await live.wait_async(run_id, max(last, live.latest(run_id)), wait_s)
        else:
            await asyncio.sleep(poll_interval_s)


LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_UNSAFE = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _hostname(value: str) -> str:
    """'127.0.0.1:8765' / '[::1]:8765' / 'localhost' -> bare lower-case host name."""
    try:
        return (urlsplit(f"//{value.strip()}").hostname or "").lower()
    except ValueError:
        return ""


def request_problem(method: str, headers: dict[str, str], allowed: frozenset[str]
                    ) -> tuple[int, str] | None:
    """The V4 server has no auth (V5), so it only trusts the owner's own browser tab and
    local tools. (status, reason) when a request must be refused, else None:
    - Host must be an allowed name (defeats DNS rebinding: a hostile page whose domain
      re-resolves to 127.0.0.1 still sends its own Host);
    - state-changing requests: an Origin header, when present, must be http(s) on an
      allowed host (defeats cross-site form/fetch posts), and the body must be JSON (a
      cross-site JSON post needs a CORS preflight, which this server never grants)."""
    if _hostname(headers.get("host", "")) not in allowed:
        return 400, "host not allowed"
    if method.upper() not in _UNSAFE:
        return None
    origin = headers.get("origin")
    if origin is not None:
        parts = urlsplit(origin)
        if parts.scheme not in ("http", "https") or (parts.hostname or "").lower() not in allowed:
            return 403, "cross-origin request refused"
    ctype = headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype != "application/json":
        return 415, "send a JSON body (Content-Type: application/json)"
    return None


def create_app(settings: Settings, *, fake: bool = False, demo: str | None = None,
               controller: RunController | None = None,
               poll_interval_s: float = 0.25,
               allowed_hosts: Iterable[str] | None = None,
               bind_host: str = "127.0.0.1") -> FastAPI:
    """controller=None builds the default api.runner.ThreadRunController(settings, fake=,
    demo=). poll_interval_s: how often the SSE stream polls the event log.
    allowed_hosts: host names the server answers to (default: 127.0.0.1, localhost, ::1;
    `aicorp serve --host X` adds X). See request_problem."""
    from aicorp.api import voice
    from aicorp.cli import offline_services
    from aicorp.observability import api as obs_api
    from aicorp.security.auth import RequestGuard

    if controller is None and settings.mode == "cloud":
        # Cloud stack: runs go to the job queue; refuse to start without Postgres + token.
        from aicorp.api.queue_runner import QueueRunController, check_cloud_settings

        check_cloud_settings(settings)
        controller = QueueRunController(settings, fake=fake, demo=demo)
    if controller is None:
        from aicorp.api.runner import ThreadRunController

        controller = ThreadRunController(settings, fake=fake, demo=demo)
    ctl: RunController = controller
    # Reads (events, org, memos, stream) never need an LLM client.
    reads = getattr(ctl, "services", None) or offline_services(settings)
    store = reads.store
    live = getattr(reads, "live", None)  # cloud stack: Redis wake-ups for SSE streams

    guard = RequestGuard(settings, host=bind_host)
    allowed = frozenset(LOCAL_HOSTS | {h.strip("[]").lower() for h in (allowed_hosts or ())})
    app = FastAPI(title="AI Corporation", version="4")

    @app.middleware("http")
    async def _guard(request: Request, call_next: Callable[[Request], Any]) -> Any:
        problem = request_problem(request.method, dict(request.headers), allowed)
        if problem is not None:
            return JSONResponse({"detail": problem[1]}, status_code=problem[0])
        # V5 (security/auth.py): bearer / cookie auth and rate limits.
        client = request.client.host if request.client else ""
        query = dict(request.query_params)
        denied = guard.check(request.method, request.url.path, dict(request.headers), query,
                             client)
        if denied is not None:
            return JSONResponse({"detail": denied[1]}, status_code=denied[0])
        response = await call_next(request)
        if (cookie := guard.login_cookie(query)) is not None:
            response.headers.append("set-cookie", cookie)
        if not request.url.path.startswith("/api/") and "cache-control" not in response.headers:
            # UI files revalidate every load (ETag makes that cheap): a cached old
            # index.html mixed with a new app.js breaks the page after an upgrade.
            response.headers["cache-control"] = "no-cache"
        return response

    app.state.controller = ctl
    app.state.store = store
    app.state.settings = settings
    app.state.fake = fake
    app.state.bind_host = bind_host

    @app.exception_handler(RequestValidationError)
    async def _invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Without echoing the rejected input back: it may be inf/NaN (not valid JSON) and
        # never needs repeating to the client.
        detail = [{k: v for k, v in err.items() if k in ("type", "loc", "msg")}
                  for err in exc.errors()]
        return JSONResponse({"detail": detail}, status_code=422)

    @app.exception_handler(NotFound)
    async def _not_found(_: Request, exc: NotFound) -> JSONResponse:
        return JSONResponse({"detail": str(exc) or "not found"}, status_code=404)

    @app.exception_handler(Busy)
    async def _busy(_: Request, exc: Busy) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(WrongState)
    async def _wrong_state(_: Request, exc: WrongState) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(AicorpError)
    async def _aicorp_error(_: Request, exc: AicorpError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=500)

    def _known(run_id: str) -> None:
        store.get_run(run_id)  # NotFound -> 404

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "fake": fake,
            "demo": (demo or "todo") if fake else None,
            "desktop": is_desktop(),
            **_cloud_health(),
        }

    def _cloud_health() -> dict[str, Any]:
        if settings.mode != "cloud":
            return {"mode": "desktop"}
        import os

        workers = getattr(ctl, "workers", None)
        return {"mode": "cloud", "workers": workers() if callable(workers) else 0,
                "api_key": fake or bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())}

    @app.get("/api/runs", response_model=list[RunSummary])
    def list_runs() -> list[RunSummary]:
        return ctl.summaries()

    @app.post("/api/runs", status_code=202, response_model=ActionAccepted)
    def start_run(req: StartRunRequest) -> ActionAccepted:
        from aicorp import account, credentials

        if settings.mode == "cloud":  # API-key models only; no folders on the owner's PC
            from aicorp.api.queue_runner import FOLDER_MESSAGE, start_problem

            problem = start_problem(settings, fake=fake)
            if problem is None and req.folder is not None:
                problem = FOLDER_MESSAGE
            if problem is not None:
                return JSONResponse({"detail": problem}, status_code=400)  # type: ignore[return-value]
        try:
            account.require_runnable(settings, fake=fake, bind_host=bind_host)
        except credentials.CredentialError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)  # type: ignore[return-value]
        if req.folder is not None:  # refuse a bad folder now, before a run exists
            from aicorp.workspace.local import FolderError, check_choice

            try:
                check = check_choice(req.folder, goal=req.goal, aicorp_home=settings.home)
            except FolderError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=400)  # type: ignore[return-value]
            if (check.get("needs_init") or check.get("empty_repo")) and not req.folder.init_git:
                return JSONResponse(  # type: ignore[return-value]
                    {"detail": f"{check['source']} is not a git repo yet: confirm that AI Corp "
                               "may run `git init` there and commit a snapshot"},
                    status_code=400)
        return ActionAccepted(run_id=ctl.start(req), action="start")

    @app.get("/api/runs/{run_id}", response_model=RunSummary)
    def get_run(run_id: str) -> RunSummary:
        return ctl.summary(run_id)

    @app.get("/api/runs/{run_id}/events")
    def get_events(run_id: str, after_seq: int = Query(0, ge=0),
                   limit: int = Query(5000, ge=1, le=50000)) -> list[dict[str, Any]]:
        _known(run_id)
        events = store.events.query(run_id, after_seq=after_seq, limit=limit)
        return [event_json(e) for e in rooms.for_office(events, settings)]

    @app.get("/api/runs/{run_id}/stream")
    def stream(run_id: str, after_seq: int = Query(0, ge=0),
               last_event_id: str | None = Header(None)) -> StreamingResponse:
        _known(run_id)
        start = _resume_seq(after_seq, last_event_id)
        return StreamingResponse(
            event_stream(store, run_id, start, poll_interval_s, busy=ctl.busy,
                         shape=None if settings.meetings_listen_default else rooms.quiet,
                         live=live),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/runs/{run_id}/org")
    def get_org(run_id: str) -> list[dict[str, Any]]:
        _known(run_id)
        return [a.model_dump(mode="json") for a in store.list_agents(run_id)]

    @app.get("/api/runs/{run_id}/memos")
    def get_memos(run_id: str) -> list[dict[str, Any]]:
        _known(run_id)
        return [m.model_dump(mode="json") for m in store.list_memos(run_id)]

    @app.get("/api/runs/{run_id}/snapshot")
    def get_snapshot(run_id: str, at_seq: int | None = Query(None, ge=0)) -> Any:
        from aicorp.bus import replay

        _known(run_id)
        try:
            snap = replay.snapshot(rooms.for_office(store.events.query(run_id), settings),
                                   at_seq=at_seq)
        except NotImplementedError:
            return JSONResponse({"detail": "snapshot is not implemented yet"},
                                status_code=501)
        return snap.model_dump(mode="json")

    # ---- listening in (docs/agent-voice-and-meetings.md) ------------------------------
    @app.get("/api/meetings/settings")
    def meeting_settings() -> dict[str, Any]:
        return {
            "listen_default": settings.meetings_listen_default,
            "stream_on_room_click": True,
            "voice_playback": settings.meetings_voice_playback,
            "transcript_store": True,  # the event log always keeps every line
            "notify_human_only_on": list(settings.meetings_notify_on),
        }

    @app.get("/api/runs/{run_id}/rooms")
    def list_rooms(run_id: str) -> list[dict[str, Any]]:
        _known(run_id)
        return rooms.list_rooms(store.events.query(run_id), store.get_run(run_id).status)

    def _room(run_id: str, room_id: str) -> None:
        _known(run_id)
        if not rooms.known_room(store.events.query(run_id), room_id):
            raise NotFound(f"room {room_id} in run {run_id}")

    @app.get("/api/runs/{run_id}/rooms/{room_id}/transcript")
    def room_transcript(run_id: str, room_id: str) -> list[dict[str, Any]]:
        _room(run_id, room_id)
        return rooms.room_lines(store.events.query(run_id), room_id,
                                rooms.voices(store, run_id))

    @app.get("/api/runs/{run_id}/rooms/{room_id}/stream")
    def room_stream(run_id: str, room_id: str, after_seq: int = Query(0, ge=0),
                    last_event_id: str | None = Header(None)) -> StreamingResponse:
        _room(run_id, room_id)
        start = _resume_seq(after_seq, last_event_id)
        return StreamingResponse(
            rooms.room_stream(store, run_id, room_id, start, poll_interval_s, busy=ctl.busy),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ---- personas: style only, stored with the org chart; the owner may edit them ----
    def _agent(run_id: str, agent_id: str) -> AgentSpec:
        _known(run_id)
        agent = store.get_agent(agent_id)
        if agent.run_id != run_id:
            raise NotFound(f"agent {agent_id} in run {run_id}")
        return agent

    @app.get("/api/runs/{run_id}/agents/{agent_id}/persona")
    def get_persona(run_id: str, agent_id: str) -> dict[str, Any]:
        agent = _agent(run_id, agent_id)
        return {"agent": agent.name,
                "persona": agent.persona.model_dump(mode="json") if agent.persona else None}

    @app.put("/api/runs/{run_id}/agents/{agent_id}/persona")
    def put_persona(run_id: str, agent_id: str, persona: Persona) -> dict[str, Any]:
        from aicorp.models.org import OWNER
        from aicorp.roles.personas import duplicate_of

        agent = _agent(run_id, agent_id)
        clash = duplicate_of(persona, [(a.name, a.persona) for a in store.list_agents(run_id)
                                       if a.persona is not None and a.id != agent.id])
        updated = store.set_agent_persona(agent.id, persona, actor_id=OWNER,
                                          reason="edited by the owner")
        return {"agent": updated.name,
                "persona": updated.persona.model_dump(mode="json") if updated.persona else None,
                "warning": (f"sounds a lot like {clash}; that's allowed, but they may be "
                            "hard to tell apart") if clash else None}

    @app.post("/api/runs/{run_id}/approve", status_code=202, response_model=ActionAccepted)
    def approve(run_id: str, req: ApproveRequest) -> ActionAccepted:
        # An explicit body ({"approved": true|false}): never approve on an empty request.
        ctl.approve(run_id, req)
        return ActionAccepted(run_id=run_id, action="approve")

    @app.post("/api/runs/{run_id}/say", status_code=202, response_model=ActionAccepted)
    def say(run_id: str, req: SayRequest) -> ActionAccepted:
        ctl.say(run_id, req)
        return ActionAccepted(run_id=run_id, action="say")

    @app.post("/api/runs/{run_id}/message", status_code=202, response_model=ActionAccepted)
    def message(run_id: str, req: MessageRequest) -> ActionAccepted:
        ctl.message(run_id, req.text)
        return ActionAccepted(run_id=run_id, action="message")

    @app.post("/api/runs/{run_id}/review", status_code=202, response_model=ActionAccepted)
    def review(run_id: str, req: ReviewRequest) -> ActionAccepted:
        """Work modes: answer "version ready" (continue / stop) or "tasks done" (add /
        finish)."""
        ctl.review(run_id, req)
        return ActionAccepted(run_id=run_id, action="review")

    @app.post("/api/runs/{run_id}/tasks", status_code=202, response_model=ActionAccepted)
    def add_tasks(run_id: str, req: TasksRequest) -> ActionAccepted:
        ctl.add_tasks(run_id, req.text)
        return ActionAccepted(run_id=run_id, action="tasks")

    @app.get("/api/runs/{run_id}/tasks")
    def get_tasks(run_id: str) -> list[dict[str, Any]]:
        _known(run_id)
        return ctl.tasks(run_id)

    @app.get("/api/runs/{run_id}/factory")
    def get_factory(run_id: str) -> dict[str, Any]:
        """Software factory: worker pool, task cards (status, reviews, PR, cost), totals."""
        _known(run_id)
        return ctl.factory(run_id)

    @app.post("/api/runs/{run_id}/resume", status_code=202, response_model=ActionAccepted)
    def resume(run_id: str) -> ActionAccepted:
        ctl.resume(run_id)
        return ActionAccepted(run_id=run_id, action="resume")

    @app.post("/api/runs/{run_id}/open-folder")
    def open_run_folder(run_id: str) -> dict[str, bool]:
        from aicorp import desktop
        from aicorp.workspace.manager import WorkspaceManager

        if not desktop.is_desktop():
            raise NotFound("not available")
        _known(run_id)
        try:
            folder = WorkspaceManager(settings)._root(run_id)
        except ValueError as exc:
            raise NotFound("not found") from exc
        if not folder.is_dir():
            raise WrongState("this run has no workspace folder yet")
        desktop.open_folder(folder)
        return {"opened": True}

    @app.post("/api/runs/{run_id}/kill", status_code=200, response_model=ActionAccepted)
    def kill(run_id: str, req: KillRequest | None = None) -> ActionAccepted:
        ctl.kill(run_id, (req or KillRequest()).reason)
        return ActionAccepted(run_id=run_id, action="kill")

    app.include_router(voice.router)
    app.include_router(obs_api.router)  # V5 S3: metrics routes
    from aicorp.api import library

    app.include_router(library.router)  # V6 S3: template library + handbook routes
    from aicorp.api import account as account_api

    app.include_router(account_api.router)  # Claude account: connect, test, models
    from aicorp.api import folders as folders_api

    app.include_router(folders_api.router)  # where projects work on the owner's PC
    # Static UI last, so it never shadows an /api route.
    if UI_DIR.is_dir():
        app.mount("/", StaticFiles(directory=str(UI_DIR), html=True), name="ui")
    return app
