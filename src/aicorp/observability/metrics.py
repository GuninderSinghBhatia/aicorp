"""`aicorp metrics [run_id]` (V5). S3 implements cmd_metrics from the event log.

Every number here is folded from the event log and nothing else (no ledger table, no runs
table), so metrics replay exactly like the office UI:

- dollars and tokens: budget.charged (one per ledger entry: payload usd, tokens_in,
  tokens_out). Summed in seq order with plain float addition, so spend per agent equals
  the ledger's spend_by_agent.
- LLM calls / errors / cached: llm.call (payload error, cached); LLM retries: the optional
  payload key "retries" on llm.call (provider-level retries are only logged today);
  fallbacks: llm.fallback.
- agents and teams: agent.hired (name, role, team); hires / retirements / idles:
  agent.hired / agent.retired / agent.idle.
- tester attempts: test.started; tester retries = attempts - 1; verdict: last test.verdict.
- outcome: run.finished = succeeded; run.failed = failed or halted (payload status).
- alerts: alert.raised, plus a derived "run_failed" alert for a failed / halted run that
  has none in the log (until the run end hook is wired, docs/change-requests.md).
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Iterable, Sequence
from typing import Any

from aicorp.config import Settings
from aicorp.errors import NotFound
from aicorp.models.events import Event, EventType

UNKNOWN_TEAM = "(none)"
TERMINAL = ("finished", "failed", "halted")


def _num(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value) if math.isfinite(value) else 0.0


def _int(value: Any) -> int:
    return int(_num(value))


def _str(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _bucket() -> dict[str, Any]:
    return {"usd": 0.0, "tokens_in": 0, "tokens_out": 0, "llm_calls": 0, "llm_errors": 0,
            "llm_retries": 0, "cached_calls": 0, "fallbacks": 0}


def run_metrics(events: Sequence[Event]) -> dict[str, Any]:
    """Metrics of ONE run from its events (seq order). Raises NotFound when empty."""
    if not events:
        raise NotFound("no events for this run")
    run_id = events[0].run_id
    run: dict[str, Any] = {"run_id": run_id, "goal": "", "template": "", "status": "planning",
                           "reason": None, "cap_usd": 0.0, "started_at": None,
                           "ended_at": None, "succeeded": None}
    total = _bucket()
    agents: dict[str, dict[str, Any]] = {}
    counts = {"hires": 0, "hires_by_agents": 0, "retirements": 0, "idles": 0,
              "tester_attempts": 0, "memos": 0, "tool_calls": 0, "tool_denied": 0,
              "budget_warnings": 0, "budget_exceeded": 0}
    alerts: list[dict[str, Any]] = []
    verdict: dict[str, Any] | None = None

    def agent(aid: str) -> dict[str, Any]:
        if aid not in agents:
            agents[aid] = {"agent_id": aid, "name": aid, "role": "", "team": UNKNOWN_TEAM,
                           "status": "active", "budget_usd": 0.0, **_bucket()}
        return agents[aid]

    for e in sorted(events, key=lambda ev: ev.seq or 0):
        p = e.payload if isinstance(e.payload, dict) else {}
        t = e.type
        if t == EventType.RUN_STARTED:
            run.update(goal=_str(p.get("goal")), template=_str(p.get("template")),
                       cap_usd=_num(p.get("budget_usd", p.get("budget"))),
                       started_at=e.ts.isoformat())
        elif t == EventType.ORG_TEMPLATE_SELECTED:
            run["template"] = _str(p.get("template"), run["template"])
        elif t == EventType.ORG_APPROVED:
            run["status"] = "running"
        elif t == EventType.HUMAN_INTERRUPT and p.get("kind") == "org_approval":
            run["status"] = "awaiting_approval"
        elif t == EventType.RUN_FINISHED:
            run.update(status="finished", reason=None, ended_at=e.ts.isoformat(), succeeded=True)
        elif t == EventType.RUN_FAILED:
            status = "halted" if p.get("status") == "halted" else "failed"
            run.update(status=status, reason=_str(p.get("reason")) or None,
                       ended_at=e.ts.isoformat(), succeeded=False)
        elif t == EventType.AGENT_HIRED and e.target_id:
            a = agent(e.target_id)
            a.update(name=_str(p.get("name"), a["name"]), role=_str(p.get("role")),
                     team=_str(p.get("team")) or UNKNOWN_TEAM, status="active",
                     budget_usd=_num(p.get("budget_usd")))
            counts["hires"] += 1
            if e.actor_id not in ("system", "owner") and e.actor_id in agents:
                counts["hires_by_agents"] += 1
        elif t == EventType.AGENT_RETIRED and e.target_id:
            agent(e.target_id)["status"] = "retired"
            counts["retirements"] += 1
        elif t == EventType.AGENT_IDLE and e.target_id:
            agent(e.target_id)["status"] = "idle"
            counts["idles"] += 1
        elif t == EventType.AGENT_REACTIVATED and e.target_id:
            agent(e.target_id)["status"] = "active"
        elif t == EventType.BUDGET_ALLOCATED and e.target_id and e.target_id in agents:
            agents[e.target_id]["budget_usd"] = _num(p.get("new"))
        elif t == EventType.BUDGET_CHARGED:
            usd = _num(p["usd"]) if "usd" in p else _num(e.cost_usd)
            tin = _int(p.get("tokens_in", e.tokens_in))
            tout = _int(p.get("tokens_out", e.tokens_out))
            for b in (total, agent(e.actor_id)):
                b["usd"] += usd
                b["tokens_in"] += tin
                b["tokens_out"] += tout
        elif t == EventType.LLM_CALL:
            error = bool(p.get("error"))
            for b in (total, agent(e.actor_id)):
                b["llm_calls"] += 1
                b["llm_errors"] += int(error)
                b["llm_retries"] += _int(p.get("retries"))
                b["cached_calls"] += int(p.get("cached") is True)
        elif t == EventType.LLM_FALLBACK:
            for b in (total, agent(e.actor_id)):
                b["fallbacks"] += 1
        elif t == EventType.TEST_STARTED:
            counts["tester_attempts"] += 1
        elif t == EventType.TEST_VERDICT:
            verdict = {"passed": p.get("passed") is True, "attempt": _int(p.get("attempt")),
                       "kind": _str(p.get("kind"), "code"), "seq": e.seq}
        elif t == EventType.MEMO_SENT:
            counts["memos"] += 1
        elif t == EventType.TOOL_CALL:
            counts["tool_calls"] += 1
        elif t == EventType.TOOL_DENIED:
            counts["tool_denied"] += 1
        elif t == EventType.BUDGET_WARNING:
            counts["budget_warnings"] += 1
        elif t == EventType.BUDGET_EXCEEDED:
            counts["budget_exceeded"] += 1
        elif t == EventType.ALERT_RAISED:
            alerts.append({"seq": e.seq, "ts": e.ts.isoformat(), "kind": _str(p.get("kind")),
                           "message": _str(p.get("message")), "derived": False,
                           "payload": p})

    if run["status"] in ("failed", "halted") and not any(
            a["kind"] == "run_failed" for a in alerts):
        alerts.append({"seq": None, "ts": run["ended_at"], "kind": "run_failed",
                       "message": f"run {run['status']}: {run['reason'] or 'no reason given'}",
                       "derived": True, "payload": {"status": run["status"],
                                                    "reason": run["reason"]}})

    # System pseudo-actors (e.g. "system" charging a reservation) keep their own row only
    # when they actually spent or called something.
    agent_rows = [a for a in agents.values()
                  if a["role"] or a["usd"] or a["llm_calls"] or a["fallbacks"]]
    teams: dict[str, dict[str, Any]] = {}
    for a in agent_rows:
        team = teams.setdefault(a["team"], {"team": a["team"], "agents": 0, **_bucket()})
        team["agents"] += 1
        for key in _bucket():
            team[key] += a[key]
    cap = run["cap_usd"]
    run.update(spent_usd=total["usd"],
               spent_fraction=(total["usd"] / cap) if cap > 0 else None)
    return {
        "run": run,
        "totals": total,
        "agents": agent_rows,
        "teams": sorted(teams.values(), key=lambda t: (-t["usd"], t["team"])),
        "counts": {**counts, "tester_retries": max(counts["tester_attempts"] - 1, 0)},
        "verdict": verdict,
        "alerts": alerts,
        "event_count": len(events),
    }


def _group(events: Iterable[Event]) -> dict[str, list[Event]]:
    runs: dict[str, list[Event]] = {}
    for e in events:
        runs.setdefault(e.run_id, []).append(e)
    return runs


def overall_metrics(events: Iterable[Event]) -> dict[str, Any]:
    """Metrics across every run in `events` (any order). Success rate = finished runs /
    runs that ended (finished, failed or halted); None while no run has ended."""
    per_run = []
    for evs in _group(events).values():
        if not any(e.type == EventType.RUN_STARTED for e in evs):
            continue  # stray events (e.g. a template.saved in a foreign log)
        per_run.append(run_metrics(evs))
    per_run.sort(key=lambda m: m["run"]["started_at"] or "", reverse=True)
    status_counts = {s: 0 for s in ("planning", "awaiting_approval", "running", *TERMINAL)}
    totals = _bucket()
    counts = {"hires": 0, "retirements": 0, "tester_retries": 0, "alerts": 0}
    for m in per_run:
        status_counts[m["run"]["status"]] = status_counts.get(m["run"]["status"], 0) + 1
        for key in totals:
            totals[key] += m["totals"][key]
        counts["hires"] += m["counts"]["hires"]
        counts["retirements"] += m["counts"]["retirements"]
        counts["tester_retries"] += m["counts"]["tester_retries"]
        counts["alerts"] += len(m["alerts"])
    ended = sum(status_counts[s] for s in TERMINAL)
    return {
        "runs": len(per_run),
        "status_counts": status_counts,
        "ended": ended,
        "succeeded": status_counts["finished"],
        "success_rate": (status_counts["finished"] / ended) if ended else None,
        "totals": totals,
        "counts": counts,
        "recent": [{**m["run"], "tokens_in": m["totals"]["tokens_in"],
                    "tokens_out": m["totals"]["tokens_out"],
                    "llm_errors": m["totals"]["llm_errors"], "alerts": len(m["alerts"]),
                    "agents": len(m["agents"])} for m in per_run],
    }


# ---- store helpers (API and CLI) ------------------------------------------------------


def metrics_for_run(store: Any, run_id: str) -> dict[str, Any]:
    events = store.events.query(run_id)
    if not events:
        raise NotFound(f"run {run_id}")
    return run_metrics(events)


def metrics_overall(store: Any) -> dict[str, Any]:
    return overall_metrics(store.events.query())


# ---- CLI ------------------------------------------------------------------------------


def _usd(x: float) -> str:
    return f"${x:.4f}"


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    widths = [max([len(h)] + [len(r[i]) for r in rows]) for i, h in enumerate(headers)]
    fmt = "  ".join(f"{{:<{w}}}" if i == 0 else f"{{:>{w}}}" for i, w in enumerate(widths))
    return [fmt.format(*headers), *(fmt.format(*r) for r in rows)]


def format_run(m: dict[str, Any]) -> str:
    run, tot, c = m["run"], m["totals"], m["counts"]
    cap = run["cap_usd"]
    frac = (f" ({run['spent_fraction']:.0%} of {_usd(cap)})"
            if run["spent_fraction"] is not None else "")
    verdict = (f", last verdict {'PASSED' if m['verdict']['passed'] else 'FAILED'}"
               if m["verdict"] else "")
    lines = [
        f"run {run['run_id']}  [{run['status']}{': ' + run['reason'] if run['reason'] else ''}]",
        f"goal: {run['goal']}",
        f"spend: {_usd(tot['usd'])}{frac}  tokens: {tot['tokens_in']} in / {tot['tokens_out']} out",
        (f"llm: {tot['llm_calls']} calls, {tot['llm_errors']} errors, "
         f"{tot['llm_retries']} retries, {tot['fallbacks']} fallbacks, "
         f"{tot['cached_calls']} cached"),
        (f"org: {c['hires']} hires ({c['hires_by_agents']} by agents), {c['retirements']} "
         f"retirements, {c['idles']} idles; tester: {c['tester_attempts']} attempts, "
         f"{c['tester_retries']} retries{verdict}"),
        "",
        "per agent:",
        *_table(["agent", "team", "role", "usd", "tok in", "tok out", "calls", "errors"],
                [[a["name"], a["team"], a["role"], _usd(a["usd"]), str(a["tokens_in"]),
                  str(a["tokens_out"]), str(a["llm_calls"]), str(a["llm_errors"])]
                 for a in m["agents"]]),
        "",
        "per team:",
        *_table(["team", "agents", "usd", "tok in", "tok out", "calls"],
                [[t["team"], str(t["agents"]), _usd(t["usd"]), str(t["tokens_in"]),
                  str(t["tokens_out"]), str(t["llm_calls"])] for t in m["teams"]]),
    ]
    lines += ["", "alerts:" if m["alerts"] else "alerts: none"]
    lines += [f"  [{a['kind']}] {a['message']}" for a in m["alerts"]]
    return "\n".join(lines)


def format_overall(m: dict[str, Any]) -> str:
    rate = f"{m['success_rate']:.0%}" if m["success_rate"] is not None else "n/a"
    tot, c = m["totals"], m["counts"]
    lines = [
        (f"runs: {m['runs']} ({m['succeeded']} finished of {m['ended']} ended; "
         f"success rate {rate})"),
        f"spend: {_usd(tot['usd'])}  tokens: {tot['tokens_in']} in / {tot['tokens_out']} out",
        (f"llm: {tot['llm_calls']} calls, {tot['llm_errors']} errors, "
         f"{tot['llm_retries']} retries, {tot['fallbacks']} fallbacks"),
        (f"org: {c['hires']} hires, {c['retirements']} retirements; tester retries "
         f"{c['tester_retries']}; alerts {c['alerts']}"),
    ]
    if m["recent"]:
        lines += ["", *_table(["run", "status", "usd", "cap", "alerts", "goal"],
                              [[r["run_id"], r["status"], _usd(r["spent_usd"]),
                                _usd(r["cap_usd"]), str(r["alerts"]), r["goal"][:50]]
                               for r in m["recent"]])]
    return "\n".join(lines)


def cmd_metrics(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.cli import offline_services

    store = offline_services(settings).store
    run_id = getattr(args, "run_id", None)
    data = metrics_for_run(store, run_id) if run_id else metrics_overall(store)
    if getattr(args, "json", False):
        sys.stdout.write(json.dumps(data, indent=2, default=str) + "\n")
    else:
        sys.stdout.write((format_run(data) if run_id else format_overall(data)) + "\n")
    return 0
