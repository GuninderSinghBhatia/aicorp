"""Observability HTTP routes (V5). S3 implements: GET /api/runs/{run_id}/metrics (tokens and
dollars per agent, team, run, retries, hires, retirements, from the event log only) and
GET /api/metrics (across runs: success rate etc.). The dashboard page lives in
src/aicorp/ui/dashboard/ (S3 owns that folder) and is served at /dashboard/."""

from __future__ import annotations

from fastapi import APIRouter

router = APIRouter()
