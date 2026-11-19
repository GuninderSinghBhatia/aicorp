"""Observability HTTP routes (V5). S3 implements: GET /api/runs/{run_id}/metrics (tokens and
dollars per agent, team, run, retries, hires, retirements, from the event log only) and
GET /api/metrics (across runs: success rate etc.). The dashboard page lives in
src/aicorp/ui/dashboard/ (S3 owns that folder) and is served at /dashboard/."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request

from aicorp.observability import metrics

router = APIRouter()


@router.get("/api/metrics")
async def all_metrics(request: Request) -> dict[str, Any]:
    """Across runs: run counts by status, success rate, total spend and tokens, LLM
    errors / retries / fallbacks, hires, retirements, tester retries, alerts, and one
    summary row per run (newest first)."""
    store = request.app.state.store
    return await asyncio.to_thread(metrics.metrics_overall, store)


@router.get("/api/runs/{run_id}/metrics")
async def run_metrics(run_id: str, request: Request) -> dict[str, Any]:
    """One run: totals, per agent, per team, counts, last verdict, alerts. 404 when the
    run has no events (NotFound is mapped by the app)."""
    store = request.app.state.store
    return await asyncio.to_thread(metrics.metrics_for_run, store, run_id)
