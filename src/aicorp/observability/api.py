"""Observability HTTP routes (V5). S3 implements: GET /api/runs/{run_id}/metrics (tokens and
dollars per agent, team, run, retries, hires, retirements, from the event log only) and
GET /api/metrics (across runs: success rate etc.). The dashboard page lives in
src/aicorp/ui/dashboard/ (S3 owns that folder) and is served at /dashboard/."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import RedirectResponse

from aicorp.errors import NotFound
from aicorp.observability import metrics
from aicorp.observability import trace as trace_mod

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


# ---- traces (docs/observability.md section 7). trace id == run id. -------------------
# Every route folds the run's event log (observability/trace.py); nothing else is stored.



def _events(request: Request, trace_id: str) -> list[Any]:
    events = request.app.state.store.events.query(trace_id)
    if not events:
        raise NotFound(f"no trace {trace_id}")
    return events


async def _trace(request: Request, trace_id: str) -> dict[str, Any]:
    events = await asyncio.to_thread(_events, request, trace_id)
    return await asyncio.to_thread(trace_mod.build_trace, events)


@router.get("/api/traces")
async def list_traces(request: Request) -> list[dict[str, Any]]:
    """One row per run, newest first: status, duration, tokens, cost, errors."""
    store = request.app.state.store

    def rows() -> list[dict[str, Any]]:
        out = []
        for run in sorted(store.list_runs(), key=lambda r: r.created_at, reverse=True):
            events = store.events.query(run.id)
            if events:
                out.append(trace_mod.build_trace(events)["summary"])
        return out

    return await asyncio.to_thread(rows)


@router.get("/api/traces/{trace_id}")
async def get_trace(trace_id: str, request: Request) -> dict[str, Any]:
    """The whole trace: summary, agents, tree, edges, spans, cost, failures."""
    return await _trace(request, trace_id)


@router.get("/api/traces/{trace_id}/summary")
async def trace_summary(trace_id: str, request: Request) -> dict[str, Any]:
    return (await _trace(request, trace_id))["summary"]


@router.get("/api/traces/{trace_id}/tree")
async def trace_tree(trace_id: str, request: Request) -> dict[str, Any]:
    """Who managed whom: the org tree and the `manages` edges."""
    t = await _trace(request, trace_id)
    return {"tree": t["tree"], "edges": [e for e in t["edges"] if e["kind"] == "manages"]}


@router.get("/api/traces/{trace_id}/handoffs")
async def trace_handoffs(trace_id: str, request: Request,
                         kind: str | None = Query(None, description="delegate, report, "
                                                  "handoff or system")
                         ) -> dict[str, Any]:
    """Who passed what to whom (memo edges), plus detected handoff loops."""
    t = await _trace(request, trace_id)
    edges = [e for e in t["edges"] if e["kind"] != "manages"
             and (kind is None or e["kind"] == kind)]
    return {"edges": edges, "loops": t["handoff_loops"]}


@router.get("/api/traces/{trace_id}/spans")
async def trace_spans(trace_id: str, request: Request) -> list[dict[str, Any]]:
    """Spans for the timeline (start order)."""
    return (await _trace(request, trace_id))["spans"]


@router.get("/api/traces/{trace_id}/events")
async def trace_events(trace_id: str, request: Request,
                       agent: str | None = Query(None, description="agent id or name"),
                       type: list[str] | None = Query(None, description="event type, or a "
                                                      "prefix ending in '.'"),
                       span: str | None = Query(None)) -> list[dict[str, Any]]:
    events = await asyncio.to_thread(_events, request, trace_id)
    who = trace_mod.resolve_agent(events, agent) if agent else None
    return [e.model_dump(mode="json")
            for e in trace_mod.filter_events(events, agent=who, types=type, span=span)]


@router.get("/api/traces/{trace_id}/cost")
async def trace_cost(trace_id: str, request: Request) -> dict[str, Any]:
    """Tokens and dollars per agent, team and model."""
    return (await _trace(request, trace_id))["cost"]


@router.get("/api/traces/{trace_id}/failures")
async def trace_failures(trace_id: str, request: Request) -> dict[str, Any]:
    """Failed spans, errors, denials, alerts, loops; the first failure and its span chain."""
    t = await _trace(request, trace_id)
    return {"failures": t["failures"], "first_failure": t["first_failure"]}


@router.get("/api/traces/{trace_id}/agents/{agent}/activity")
async def trace_agent_activity(trace_id: str, agent: str, request: Request) -> dict[str, Any]:
    """Everything one agent (id or name) did, in order."""
    events = await asyncio.to_thread(_events, request, trace_id)
    return await asyncio.to_thread(trace_mod.agent_activity, events,
                                   trace_mod.resolve_agent(events, agent))


@router.get("/api/agents/{agent_id}/activity")
async def agent_activity(agent_id: str, request: Request) -> dict[str, Any]:
    """Everything one agent did; the run is looked up from the agent id."""
    store = request.app.state.store
    spec = await asyncio.to_thread(store.get_agent, agent_id)  # NotFound -> 404
    events = await asyncio.to_thread(_events, request, spec.run_id)
    return await asyncio.to_thread(trace_mod.agent_activity, events, agent_id)


@router.get("/api/traces/{trace_id}/live")
async def trace_live(trace_id: str) -> RedirectResponse:
    """The live feed is the run's SSE stream (docs/event-stream.md)."""
    return RedirectResponse(f"/api/runs/{trace_id}/stream", status_code=307)
