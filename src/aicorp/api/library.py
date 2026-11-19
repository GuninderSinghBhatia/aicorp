"""Template library and handbook routes (V6 S3). FROZEN paths (Phase 0); S3 implements:

GET /api/templates        -> templates_store.template_library(...) (built-in + saved)
GET /api/handbook         -> handbook.all_lessons(...) as JSON, newest first
GET /api/runs/{run_id}/forecast -> the run's latest org.forecast payload (404 if none)

Read-only. app.state.store and app.state.settings are set by create_app. The office UI
(Lead, at integration) shows the library and the forecast in the approval dialog.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

router = APIRouter()


@router.get("/api/templates")
async def templates(request: Request) -> list[dict[str, Any]]:
    raise HTTPException(status_code=501, detail="template library: V6 S3")


@router.get("/api/handbook")
async def handbook(request: Request) -> list[dict[str, Any]]:
    raise HTTPException(status_code=501, detail="handbook: V6 S3")


@router.get("/api/runs/{run_id}/forecast")
async def forecast(run_id: str, request: Request) -> dict[str, Any]:
    raise HTTPException(status_code=501, detail="forecast: V6 S3")
