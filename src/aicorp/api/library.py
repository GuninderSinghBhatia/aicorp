"""Template library and handbook routes (V6 S3). FROZEN paths (Phase 0); S3 implements:

GET /api/templates        -> templates_store.template_library(...) (built-in + saved)
GET /api/handbook         -> handbook.all_lessons(...) as JSON, newest first
GET /api/runs/{run_id}/forecast -> the run's latest org.forecast payload (404 if none)

Read-only. app.state.store and app.state.settings are set by create_app. The office UI
(Lead, at integration) shows the library and the forecast in the approval dialog.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from aicorp.models.events import EventType

router = APIRouter()


def _services(request: Request) -> Any:
    """The read-only part of Services these routes need (store + settings)."""
    return SimpleNamespace(store=request.app.state.store, settings=request.app.state.settings)


@router.get("/api/templates")
async def templates(request: Request) -> list[dict[str, Any]]:
    from aicorp.roles.templates_store import template_library

    return await run_in_threadpool(template_library, _services(request))


@router.get("/api/handbook")
async def handbook(request: Request) -> list[dict[str, Any]]:
    from aicorp.roles import handbook as hb

    lessons = await run_in_threadpool(hb.all_lessons, _services(request))
    return [lesson.model_dump() for lesson in lessons]


@router.get("/api/runs/{run_id}/forecast")
async def forecast(run_id: str, request: Request) -> dict[str, Any]:
    store = request.app.state.store

    def latest() -> dict[str, Any] | None:
        store.get_run(run_id)  # NotFound -> 404 (create_app's handler)
        events = store.events.query(run_id, types=[EventType.ORG_FORECAST])
        return dict(events[-1].payload) if events else None

    payload = await run_in_threadpool(latest)
    if payload is None:
        raise HTTPException(status_code=404, detail="no forecast for this run")
    return payload
