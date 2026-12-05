"""Traces, derived from the event log (docs/observability.md).

One run = one trace (trace_id = run_id). Nothing here is stored: every view is folded from
the run's events, so it is the same for a live run, a finished run and a replay.

Answers: who did what (spans, activity), who managed whom (the `manages` tree), who handed
off to whom (memo edges, classed as delegate / report / handoff), what it cost (per agent,
team and model) and where it failed (failures, the first failure and its span chain).

Edge kinds:
- manages:  manager -> report, from agent.hired (parent_id) and agent.reparented.
- delegate: a memo from a manager (or the owner) down to its direct report.
- report:   a memo from a report up to its manager.
- handoff:  a memo between peers (neither manages the other).
- system:   a memo from "system" (e.g. a failed turn reported to the manager).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from aicorp.errors import NotFound
from aicorp.models.events import Event, EventType

HANDOFF_LOOP_ROUND_TRIPS = 3  # A->B->A more than this many times in a row is a loop
_PSEUDO = ("owner", "system")

# Event types that mean something went wrong (severity "error") or nearly so ("warn").
_ERROR_TYPES = {EventType.RUN_FAILED, EventType.BUDGET_EXCEEDED, EventType.SANDBOX_LIMIT_HIT,
                EventType.BACKUP_FAILED}
_WARN_TYPES = {EventType.TOOL_DENIED, EventType.LLM_FALLBACK, EventType.SECURITY_FLAGGED,
               EventType.REPO_DENIED, EventType.BUDGET_WARNING, EventType.ALERT_RAISED}


def _s(v: Any, default: str = "") -> str:
    return v if isinstance(v, str) else default


def _n(v: Any) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


def _iso(ts: datetime | None) -> str | None:
    return ts.isoformat() if ts is not None else None


def _ms(a: datetime | None, b: datetime | None) -> int | None:
    if a is None or b is None:
        return None
    return max(0, int((b - a).total_seconds() * 1000))


def _scalars(p: dict[str, Any]) -> str:
    """'k=v, ...' of a payload's short scalar values (a message for events without one)."""
    parts = []
    for k, v in p.items():
        if isinstance(v, float):
            parts.append(f"{k}={v:.4g}")
        elif isinstance(v, (str, int, bool)) and len(str(v)) <= 60:
            parts.append(f"{k}={v}")
    return ", ".join(parts[:6])


def _p(e: Event) -> dict[str, Any]:
    return e.payload if isinstance(e.payload, dict) else {}


class _Fold:
    """One pass over the events (seq order)."""

    def __init__(self, events: Sequence[Event]) -> None:
        self.events = sorted(events, key=lambda e: e.seq or 0)
        self.run: dict[str, Any] = {"trace_id": self.events[0].run_id, "goal": "",
                                    "template": "", "status": "planning", "reason": None,
                                    "started_at": None, "ended_at": None}
        self.agents: dict[str, dict[str, Any]] = {}
        self.edges: list[dict[str, Any]] = []
        self.spans: dict[str, dict[str, Any]] = {}
        self.models: dict[str, dict[str, Any]] = {}
        self.failures: list[dict[str, Any]] = []
        self.event_span: dict[str, str] = {}  # event id -> span id it ran in
        for e in self.events:
            self._one(e)

    # ---- helpers ------------------------------------------------------------------
    def agent(self, aid: str) -> dict[str, Any]:
        if aid not in self.agents:
            self.agents[aid] = {
                "agent_id": aid, "name": aid, "role": "", "team": "", "manager_id": None,
                "model": "", "spawned_by": None, "spawned_at": None, "terminated_at": None,
                "terminate_reason": None, "status": "active", "known": False,
                "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "llm_calls": 0,
                "tool_calls": 0, "spans": 0, "errors": 0, "memos_sent": 0,
                "memos_received": 0}
        return self.agents[aid]

    def name(self, aid: str | None) -> str:
        if not aid:
            return ""
        a = self.agents.get(aid)
        return a["name"] if a else aid

    def span_of(self, e: Event) -> str | None:
        if e.type == EventType.SPAN_STARTED:
            return e.id
        pid = e.parent_event_id
        return pid if pid in self.spans else None

    def fail(self, e: Event, kind: str, severity: str, message: str,
             agent_id: str | None = None) -> None:
        aid = agent_id if agent_id is not None else e.actor_id
        self.failures.append({
            "seq": e.seq, "ts": _iso(e.ts), "event_id": e.id, "type": str(e.type),
            "kind": kind, "severity": severity, "agent_id": aid,
            "agent_name": self.name(aid), "span_id": self.span_of(e),
            "message": message[:300]})
        if severity == "error" and aid in self.agents:
            self.agents[aid]["errors"] += 1

    # ---- the fold -----------------------------------------------------------------
    def _one(self, e: Event) -> None:  # noqa: C901 - one switch over event types
        p = _p(e)
        t = e.type
        if self.run["started_at"] is None:
            self.run["started_at"] = _iso(e.ts)
        self.run["last_ts"] = _iso(e.ts)
        sid = self.span_of(e)
        if sid:
            self.event_span[e.id] = sid
            if t != EventType.SPAN_STARTED:
                self.spans[sid]["event_count"] += 1

        if t == EventType.RUN_STARTED:
            self.run.update(goal=_s(p.get("goal")), template=_s(p.get("template")),
                            started_at=_iso(e.ts))
        elif t == EventType.ORG_TEMPLATE_SELECTED:
            self.run["template"] = _s(p.get("template"), self.run["template"])
        elif t == EventType.HUMAN_INTERRUPT and p.get("kind") == "org_approval":
            self.run["status"] = "awaiting_approval"
        elif t == EventType.ORG_APPROVED:
            self.run["status"] = "running"
        elif t == EventType.RUN_FINISHED:
            self.run.update(status="finished", reason=None, ended_at=_iso(e.ts))
        elif t == EventType.RUN_FAILED:
            status = "halted" if p.get("status") == "halted" else "failed"
            reason = _s(p.get("reason")) or None
            self.run.update(status=status, reason=reason, ended_at=_iso(e.ts))
            if reason != "rejected_by_owner":
                self.fail(e, "run_" + status, "error", f"run {status}: {reason or 'no reason'}")
        elif t == EventType.AGENT_HIRED and e.target_id:
            a = self.agent(e.target_id)
            a.update(name=_s(p.get("name"), a["name"]), role=_s(p.get("role")),
                     team=_s(p.get("team")), model=_s(p.get("model")),
                     manager_id=_s(p.get("parent_id")) or None, spawned_by=e.actor_id,
                     spawned_at=_iso(e.ts), status="active", known=True)
            if a["manager_id"]:
                self.edges.append(self._edge(e, "manages", a["manager_id"], e.target_id,
                                             reason=f"hired as {a['role'] or 'agent'}"))
        elif t == EventType.AGENT_REPARENTED and e.target_id:
            a = self.agent(e.target_id)
            new = _s(p.get("new_parent_id")) or None
            a["manager_id"] = new
            if new:
                self.edges.append(self._edge(e, "manages", new, e.target_id,
                                             reason=_s(p.get("reason"), "reparented")))
        elif t == EventType.AGENT_RETIRED and e.target_id:
            a = self.agent(e.target_id)
            a.update(status="retired", terminated_at=_iso(e.ts),
                     terminate_reason=_s(p.get("reason")) or None)
        elif t == EventType.AGENT_IDLE and e.target_id:
            self.agent(e.target_id)["status"] = "idle"
        elif t == EventType.AGENT_REACTIVATED and e.target_id:
            self.agent(e.target_id)["status"] = "active"
        elif t == EventType.MEMO_SENT:
            self._memo(e, p)
        elif t == EventType.HANDOFF:  # software factory: a typed hand-over
            self.edges.append(self._edge(
                e, "handoff", _s(p.get("from_id")) or e.actor_id,
                _s(p.get("to_id")) or (e.target_id or ""), reason=_s(p.get("schema")),
                task_id=_s(p.get("task_id")) or None))
        elif t == EventType.LLM_CALL:
            self._llm(e, p)
        elif t == EventType.TOOL_CALL:
            self.agent(e.actor_id)["tool_calls"] += 1
            if p.get("ok") is False:
                self.fail(e, "tool_error", "warn",
                          f"{_s(p.get('tool'), 'tool')} failed: {_s(p.get('error'))}")
        elif t == EventType.SPAN_STARTED:
            self._span_start(e, p)
        elif t == EventType.SPAN_ENDED:
            self._span_end(e, p)
        elif t == EventType.TEST_VERDICT and p.get("passed") is False:
            failures = p.get("failures")
            n = len(failures) if isinstance(failures, list) else 0
            self.fail(e, "test_failed", "error",
                      f"tester verdict: failed (attempt {int(_n(p.get('attempt')))}, "
                      f"{n} failure(s))")
        elif t in _ERROR_TYPES or t in _WARN_TYPES:
            sev = "error" if t in _ERROR_TYPES else "warn"
            if t == EventType.ALERT_RAISED and p.get("kind") == "run_failed":
                return  # the run.failed event already is the failure
            aid = _s(p.get("agent_id")) or e.actor_id
            msg = (_s(p.get("message")) or _s(p.get("reason")) or _s(p.get("error"))
                   or _scalars(p) or str(t))
            self.fail(e, str(t).replace(".", "_"), sev, f"{t}: {msg}", agent_id=aid)

    def _edge(self, e: Event, kind: str, frm: str, to: str, *, reason: str = "",
              **extra: Any) -> dict[str, Any]:
        return {"edge_id": e.id, "seq": e.seq, "ts": _iso(e.ts), "kind": kind,
                "from_agent": frm, "to_agent": to, "from_name": self.name(frm),
                "to_name": self.name(to), "span_id": self.span_of(e), "reason": reason,
                **extra}

    def _memo(self, e: Event, p: dict[str, Any]) -> None:
        frm, to = e.actor_id, e.target_id or ""
        if frm in self.agents:
            self.agents[frm]["memos_sent"] += 1
        if to in self.agents:
            self.agents[to]["memos_received"] += 1
        to_mgr = self.agents.get(to, {}).get("manager_id")
        frm_mgr = self.agents.get(frm, {}).get("manager_id")
        if frm == "system":
            kind = "system"
        elif frm == "owner" or (to_mgr is not None and to_mgr == frm):
            kind = "delegate"
        elif frm_mgr is not None and frm_mgr == to:
            kind = "report"
        else:
            kind = "handoff"
        subject = _s(p.get("subject"))
        self.edges.append(self._edge(
            e, kind, frm, to, reason=subject or _s(p.get("kind")),
            memo_id=_s(p.get("memo_id")), memo_kind=_s(p.get("kind")),
            thread_id=_s(p.get("thread_id")) or None))

    def _llm(self, e: Event, p: dict[str, Any]) -> None:
        a = self.agent(e.actor_id)
        a["llm_calls"] += 1
        a["tokens_in"] += int(e.tokens_in or 0)
        a["tokens_out"] += int(e.tokens_out or 0)
        a["cost_usd"] += float(e.cost_usd or 0.0)
        model = _s(p.get("model"), "unknown")
        m = self.models.setdefault(model, {"model": model, "llm_calls": 0, "tokens_in": 0,
                                           "tokens_out": 0, "cost_usd": 0.0, "errors": 0})
        m["llm_calls"] += 1
        m["tokens_in"] += int(e.tokens_in or 0)
        m["tokens_out"] += int(e.tokens_out or 0)
        m["cost_usd"] += float(e.cost_usd or 0.0)
        sid = self.span_of(e)
        if sid:
            s = self.spans[sid]
            s["tokens_in"] += int(e.tokens_in or 0)
            s["tokens_out"] += int(e.tokens_out or 0)
            s["cost_usd"] += float(e.cost_usd or 0.0)
            s["llm_calls"] += 1
        if p.get("error"):
            m["errors"] += 1
            self.fail(e, "llm_error", "error", f"{model} call failed: {_s(p.get('error'))}")

    def _span_start(self, e: Event, p: dict[str, Any]) -> None:
        parent = e.parent_event_id if e.parent_event_id in self.spans else None
        if e.actor_id not in _PSEUDO:
            self.agent(e.actor_id)["spans"] += 1
        self.spans[e.id] = {
            "span_id": e.id, "parent_span_id": parent, "name": _s(p.get("name"), "span"),
            "agent_id": e.actor_id, "agent_name": _s(p.get("agent_name")) or self.name(e.actor_id),
            "role": _s(p.get("role")), "team": _s(p.get("team")),
            "manager_id": _s(p.get("manager_id")) or None, "status": "open",
            "started_at": _iso(e.ts), "ended_at": None, "duration_ms": None,
            "start_seq": e.seq, "end_seq": None, "event_count": 0, "llm_calls": 0,
            "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "outcome": "", "error": None,
            "superstep": p.get("superstep") if isinstance(p.get("superstep"), int) else None,
            "_ts": e.ts}

    def _span_end(self, e: Event, p: dict[str, Any]) -> None:
        s = self.spans.get(e.parent_event_id or "")
        if s is None:
            return
        status = _s(p.get("status"), "ok")
        dur = p.get("duration_ms")
        s.update(status=status, ended_at=_iso(e.ts), end_seq=e.seq,
                 duration_ms=int(dur) if isinstance(dur, (int, float)) else _ms(s["_ts"], e.ts),
                 outcome=_s(p.get("outcome")), error=_s(p.get("error")) or None)
        s["event_count"] -= 1  # the span.ended event itself is not work inside the span
        if status in ("error", "aborted", "halted"):
            label = _s(p.get("error_type")) or _s(p.get("outcome")) or status
            self.fail(e, f"span_{status}", "error" if status == "error" else "warn",
                      f"{s['name']} by {s['agent_name']} {status}: {label}",
                      agent_id=s["agent_id"])


# ---- public API ---------------------------------------------------------------------


def _loops(edges: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Ping-pong between two agents: consecutive memos alternating A->B, B->A ... More
    than `limit` round trips in a row is a loop."""
    pairs: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for edge in edges:
        if edge["kind"] in ("manages", "system") or edge["from_agent"] in _PSEUDO:
            continue
        key = tuple(sorted((edge["from_agent"], edge["to_agent"])))
        pairs[key].append(edge)  # type: ignore[index]
    out = []
    for (a, b), seq in pairs.items():
        best = run = 1
        best_end = 0
        for i in range(1, len(seq)):
            run = run + 1 if seq[i]["from_agent"] != seq[i - 1]["from_agent"] else 1
            if run > best:
                best, best_end = run, i
        round_trips = best // 2
        if round_trips > limit:
            first = seq[0]
            name = {first["from_agent"]: first["from_name"], first["to_agent"]: first["to_name"]}
            out.append({"agents": [a, b], "names": [name.get(a, a), name.get(b, b)],
                        "round_trips": round_trips, "last_seq": seq[best_end]["seq"]})
    return out


def _chain(spans: dict[str, dict[str, Any]], span_id: str | None) -> list[dict[str, Any]]:
    chain = []
    seen: set[str] = set()
    while span_id and span_id in spans and span_id not in seen:
        seen.add(span_id)
        s = spans[span_id]
        chain.append({"span_id": span_id, "name": s["name"], "agent_name": s["agent_name"],
                      "status": s["status"]})
        span_id = s["parent_span_id"]
    return chain


def _tree(agents: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    known = {aid: a for aid, a in agents.items() if a["known"]}
    kids: dict[str | None, list[str]] = defaultdict(list)
    for aid, a in known.items():
        parent = a["manager_id"] if a["manager_id"] in known else None
        kids[parent].append(aid)

    def node(aid: str, depth: int, seen: frozenset[str]) -> dict[str, Any]:
        a = known[aid]
        return {"agent_id": aid, "name": a["name"], "role": a["role"], "team": a["team"],
                "status": a["status"], "model": a["model"], "depth": depth,
                "cost_usd": a["cost_usd"], "tokens": a["tokens_in"] + a["tokens_out"],
                "errors": a["errors"],
                "children": [node(c, depth + 1, seen | {c}) for c in kids.get(aid, [])
                             if c not in seen]}

    return [node(r, 0, frozenset({r})) for r in kids.get(None, [])]


def build_trace(events: Sequence[Event], *,
                loop_round_trips: int = HANDOFF_LOOP_ROUND_TRIPS) -> dict[str, Any]:
    """Everything about one run, from its events. Raises NotFound when there are none."""
    if not events:
        raise NotFound("no events for this run")
    f = _Fold(events)
    terminal = f.run["status"] in ("finished", "failed", "halted")
    spans = f.spans
    for s in spans.values():
        s.pop("_ts", None)
        if s["status"] == "open" and terminal:
            s["status"] = "unfinished"
    if terminal:
        for s in spans.values():
            if s["status"] == "unfinished" and s["name"] != "finish":
                f.failures.append({
                    "seq": s["start_seq"], "ts": s["started_at"], "event_id": s["span_id"],
                    "type": "span.started", "kind": "span_unfinished", "severity": "warn",
                    "agent_id": s["agent_id"], "agent_name": s["agent_name"],
                    "span_id": s["span_id"],
                    "message": f"{s['name']} by {s['agent_name']} never ended"})
    loops = _loops(f.edges, loop_round_trips)
    for loop in loops:
        f.failures.append({
            "seq": loop["last_seq"], "ts": None, "event_id": None, "type": "memo.sent",
            "kind": "handoff_loop", "severity": "warn", "agent_id": loop["agents"][0],
            "agent_name": " <-> ".join(loop["names"]), "span_id": None,
            "message": f"{' and '.join(loop['names'])} passed work back and forth "
                       f"{loop['round_trips']} times in a row"})
    f.failures.sort(key=lambda x: (x["seq"] or 0))
    for fl in f.failures:
        fl["chain"] = _chain(spans, fl["span_id"])
    first = next((fl for fl in f.failures if fl["severity"] == "error"), None)

    agents = [a for a in f.agents.values()
              if a["known"] or a["llm_calls"] or a["spans"] or a["cost_usd"]]
    for a in agents:
        a["manager_name"] = f.name(a["manager_id"]) if a["manager_id"] else None
        a["spawned_by_name"] = f.name(a["spawned_by"]) if a["spawned_by"] else None
    teams: dict[str, dict[str, Any]] = {}
    for a in agents:
        team = a["team"] or "(none)"
        tb = teams.setdefault(team, {"team": team, "agents": 0, "llm_calls": 0,
                                     "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0})
        tb["agents"] += 1
        for k in ("llm_calls", "tokens_in", "tokens_out", "cost_usd"):
            tb[k] += a[k]
    tokens_in = sum(a["tokens_in"] for a in agents)
    tokens_out = sum(a["tokens_out"] for a in agents)
    cost = sum(a["cost_usd"] for a in agents)
    ended = f.run["ended_at"] or f.run.get("last_ts")
    run = dict(f.run)
    run.pop("last_ts", None)
    started = f.events[0].ts
    last = f.events[-1].ts
    span_list = sorted(spans.values(), key=lambda s: s["start_seq"] or 0)
    edge_kinds = Counter(e["kind"] for e in f.edges)
    return {
        "summary": {
            **run, "run_id": run["trace_id"], "duration_ms": _ms(started, last),
            "last_event_at": ended, "total_tokens": tokens_in + tokens_out,
            "tokens_in": tokens_in, "tokens_out": tokens_out, "total_cost": cost,
            "agents": sum(1 for a in agents if a["known"]), "spans": len(span_list),
            "events": len(f.events), "errors": sum(1 for x in f.failures
                                                   if x["severity"] == "error"),
            "warnings": sum(1 for x in f.failures if x["severity"] == "warn"),
            "edges": dict(edge_kinds)},
        "agents": agents,
        "tree": _tree(f.agents),
        "edges": f.edges,
        "spans": span_list,
        "cost": {
            "total_usd": cost, "tokens_in": tokens_in, "tokens_out": tokens_out,
            "by_agent": sorted(({"agent_id": a["agent_id"], "name": a["name"],
                                 "role": a["role"], "team": a["team"],
                                 "llm_calls": a["llm_calls"], "tokens_in": a["tokens_in"],
                                 "tokens_out": a["tokens_out"], "cost_usd": a["cost_usd"]}
                                for a in agents), key=lambda r: -r["cost_usd"]),
            "by_team": sorted(teams.values(), key=lambda r: -r["cost_usd"]),
            "by_model": sorted(f.models.values(), key=lambda r: -r["cost_usd"])},
        "failures": f.failures,
        "first_failure": first,
        "handoff_loops": loops,
    }


def filter_events(events: Sequence[Event], *, agent: str | None = None,
                  types: Sequence[str] | None = None, span: str | None = None
                  ) -> list[Event]:
    """Events of one run filtered by actor/target agent id, type (exact, or a prefix
    ending in '.', e.g. 'repo.'), and span id."""
    out = []
    for e in sorted(events, key=lambda ev: ev.seq or 0):
        if agent and agent not in (e.actor_id, e.target_id):
            continue
        if types and not any(str(e.type) == t or (t.endswith(".") and str(e.type).startswith(t))
                             for t in types):
            continue
        if span and e.id != span and e.parent_event_id != span:
            continue
        out.append(e)
    return out


_ACTIVITY = {
    EventType.SPAN_STARTED: "span", EventType.SPAN_ENDED: "span",
    EventType.LLM_CALL: "llm", EventType.TOOL_CALL: "tool", EventType.TOOL_DENIED: "tool",
    EventType.MEMO_SENT: "memo", EventType.AGENT_HIRED: "org",
    EventType.AGENT_RETIRED: "org", EventType.AGENT_IDLE: "org",
    EventType.AGENT_REACTIVATED: "org", EventType.ARTIFACT_WRITTEN: "artifact",
    EventType.TEST_STARTED: "test", EventType.TEST_VERDICT: "test",
    EventType.REPO_CREATED: "git", EventType.REPO_BRANCH_CREATED: "git",
    EventType.REPO_PUSHED: "git", EventType.REPO_PR_OPENED: "git",
    EventType.REPO_MERGED: "git", EventType.REPO_DENIED: "git",
    EventType.MEETING_MESSAGE: "meeting", EventType.BUDGET_EXCEEDED: "budget",
    EventType.HR_REPORT: "hr",
}


def _activity_line(e: Event, names: dict[str, str]) -> str:
    p = _p(e)
    t = e.type
    other = names.get(e.target_id or "", e.target_id or "")
    if t == EventType.SPAN_STARTED:
        return f"started {_s(p.get('name'), 'span')}"
    if t == EventType.SPAN_ENDED:
        return (f"ended {_s(p.get('name'), 'span')}: {_s(p.get('status'), 'ok')}"
                f" ({int(_n(p.get('duration_ms')))} ms) {_s(p.get('outcome'))}").strip()
    if t == EventType.LLM_CALL:
        if p.get("error"):
            return f"LLM call to {_s(p.get('model'))} failed: {_s(p.get('error'))}"
        calls = p.get("tool_calls") if isinstance(p.get("tool_calls"), list) else []
        return (f"LLM {_s(p.get('model'))}: {e.tokens_in}+{e.tokens_out} tokens, "
                f"${e.cost_usd:.4f}" + (f", asks for {', '.join(map(str, calls))}"
                                        if calls else ""))
    if t == EventType.TOOL_CALL:
        ok = "ok" if p.get("ok") is not False else f"failed: {_s(p.get('error'))[:80]}"
        return f"tool {_s(p.get('tool'))} {ok}"
    if t == EventType.TOOL_DENIED:
        return f"tool {_s(p.get('tool'))} denied: {_s(p.get('reason'))}"
    if t == EventType.MEMO_SENT:
        return f"memo {_s(p.get('kind'))} to {other}: {_s(p.get('subject'))}"
    if t == EventType.AGENT_HIRED:
        return f"hired {_s(p.get('name'))} ({_s(p.get('role'))})"
    if t == EventType.TEST_VERDICT:
        return f"test verdict: {'passed' if p.get('passed') else 'failed'}"
    if t == EventType.ARTIFACT_WRITTEN:
        return f"wrote {_s(p.get('path'))}"
    if str(t).startswith("repo."):
        return f"{t} {_s(p.get('repo'))} {_s(p.get('branch'))} {p.get('number') or ''}".strip()
    return str(t)


def agent_activity(events: Sequence[Event], agent_id: str) -> dict[str, Any]:
    """Everything one agent did or received, in order."""
    names: dict[str, str] = {}
    for e in events:
        if e.type == EventType.AGENT_HIRED and e.target_id:
            names[e.target_id] = _s(_p(e).get("name"), e.target_id)
    items = []
    for e in sorted(events, key=lambda ev: ev.seq or 0):
        mine = e.actor_id == agent_id
        to_me = e.target_id == agent_id
        if not (mine or to_me) or e.type not in _ACTIVITY:
            continue
        line = _activity_line(e, names)
        if e.type == EventType.AGENT_HIRED and to_me and not mine:
            line = (f"hired as {_s(_p(e).get('role'), 'agent')} by "
                    f"{names.get(e.actor_id, e.actor_id)}")
        if e.type == EventType.MEMO_SENT and to_me and not mine:
            line = (f"memo {_s(_p(e).get('kind'))} from {names.get(e.actor_id, e.actor_id)}: "
                    f"{_s(_p(e).get('subject'))}")
        items.append({"seq": e.seq, "ts": _iso(e.ts), "type": str(e.type),
                      "category": _ACTIVITY[e.type], "direction": "out" if mine else "in",
                      "span_id": e.id if e.type == EventType.SPAN_STARTED else e.parent_event_id,
                      "tokens_in": e.tokens_in, "tokens_out": e.tokens_out,
                      "cost_usd": e.cost_usd, "text": line})
    if not items and agent_id not in names:
        raise NotFound(f"no activity for agent {agent_id}")
    return {"agent_id": agent_id, "name": names.get(agent_id, agent_id), "items": items}


def trace_for_run(store: Any, run_id: str) -> dict[str, Any]:
    return build_trace(store.events.query(run_id))


# ---- text (CLI) -----------------------------------------------------------------------


def _usd(x: float) -> str:
    return f"${x:,.4f}"


def _dur(ms: int | None) -> str:
    if ms is None:
        return "-"
    if ms < 1000:
        return f"{ms} ms"
    s = ms / 1000
    return f"{s:.1f} s" if s < 120 else f"{s / 60:.1f} min"


def format_trace(t: dict[str, Any], *, max_edges: int = 40, max_spans: int = 40) -> str:
    s = t["summary"]
    lines = [
        f"trace {s['trace_id']}  [{s['status']}" + (f": {s['reason']}" if s["reason"] else "")
        + "]",
        f"goal: {s['goal'][:120]}",
        f"{s['agents']} agents, {s['spans']} spans, {s['events']} events, "
        f"{_dur(s['duration_ms'])}, {s['total_tokens']:,} tokens, {_usd(s['total_cost'])}, "
        f"{s['errors']} error(s), {s['warnings']} warning(s)",
        "", "WHO MANAGED WHOM"]

    def walk(nodes: list[dict[str, Any]], prefix: str) -> None:
        for i, n in enumerate(nodes):
            last = i == len(nodes) - 1
            mark = "`- " if last else "|- "
            flag = f"  !{n['errors']} error(s)" if n["errors"] else ""
            lines.append(f"{prefix}{mark}{n['name']} ({n['role'] or '?'}, {n['status']}) "
                         f"{n['tokens']:,} tok {_usd(n['cost_usd'])}{flag}")
            walk(n["children"], prefix + ("   " if last else "|  "))

    walk(t["tree"], "  ")
    if not t["tree"]:
        lines.append("  (no agents)")
    memo_edges = [e for e in t["edges"] if e["kind"] != "manages"]
    lines += ["", f"WHO HANDED OFF TO WHOM ({len(memo_edges)} memo(s))"]
    for e in memo_edges[-max_edges:]:
        lines.append(f"  #{e['seq']:<5} {e['kind']:<8} {e['from_name']} -> {e['to_name']}: "
                     f"{e['reason'][:70]}")
    if len(memo_edges) > max_edges:
        lines.append(f"  ... {len(memo_edges) - max_edges} earlier memo(s) not shown")
    lines += ["", f"SPANS ({len(t['spans'])})"]
    for sp in t["spans"][-max_spans:]:
        lines.append(f"  #{sp['start_seq']:<5} {sp['agent_name'][:18]:<18} {sp['name']:<14} "
                     f"{sp['status']:<11} {_dur(sp['duration_ms']):>9}  "
                     f"{sp['llm_calls']} llm  {_usd(sp['cost_usd'])}")
    if len(t["spans"]) > max_spans:
        lines.append(f"  ... {len(t['spans']) - max_spans} earlier span(s) not shown")
    lines += ["", "COST BY MODEL"]
    for m in t["cost"]["by_model"]:
        lines.append(f"  {m['model'][:40]:<40} {m['llm_calls']:>4} calls "
                     f"{m['tokens_in'] + m['tokens_out']:>10,} tok {_usd(m['cost_usd'])}")
    lines += ["", f"FAILURES ({len(t['failures'])})"]
    for fl in t["failures"]:
        lines.append(f"  #{fl['seq'] or '-':<5} {fl['severity']:<5} {fl['kind']:<18} "
                     f"{fl['message'][:90]}")
    if t["first_failure"]:
        ff = t["first_failure"]
        chain = " <- ".join(f"{c['name']}({c['agent_name']})" for c in ff["chain"]) or "-"
        lines += ["", f"FIRST FAILURE: #{ff['seq']} {ff['agent_name']}: {ff['message'][:100]}",
                  f"  span chain: {chain}"]
    return "\n".join(lines)


def format_activity(a: dict[str, Any]) -> str:
    lines = [f"activity of {a['name']} ({a['agent_id']}), {len(a['items'])} item(s)"]
    for it in a["items"]:
        arrow = "<-" if it["direction"] == "in" else "->"
        lines.append(f"  #{it['seq']:<5} {it['category']:<8} {arrow} {it['text'][:110]}")
    return "\n".join(lines)


def resolve_agent(events: Sequence[Event], who: str) -> str:
    """An agent id from an id or a (case-insensitive) name."""
    for e in events:
        if e.type == EventType.AGENT_HIRED and e.target_id and (
                e.target_id == who or _s(_p(e).get("name")).lower() == who.lower()):
            return e.target_id
    return who


def cmd_trace(args: argparse.Namespace, settings: Any) -> int:
    """`aicorp trace <run_id> [--agent NAME] [--json]`: who did what, who managed whom,
    who handed off to whom, what it cost and where it failed."""
    from aicorp.cli import offline_services

    store = offline_services(settings).store
    events = store.events.query(args.run_id)
    if getattr(args, "agent", None):
        data = agent_activity(events, resolve_agent(events, args.agent))
        text = format_activity
    else:
        data = build_trace(events)
        text = format_trace
    if getattr(args, "json", False):
        sys.stdout.write(json.dumps(data, indent=2, default=str) + "\n")
    else:
        sys.stdout.write(text(data) + "\n")
    return 0
