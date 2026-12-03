"""Test fakes. FROZEN (Phase 0); streams may add their own fakes in their own test files.

- FakeLLM, tool_call, text: scripted LLM (re-exported from aicorp.runtime.fake_llm).
- InMemoryStore: a dict-backed aicorp.bus.contracts.Store with the same event-emission
  rules, so streams can test without the SQLite store (S1) being merged.
- PassGate / FlatLedger / MemKillSwitch: minimal governance stand-ins for non-governance
  streams (they implement kill + budget the simple way).
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Sequence
from typing import Any

from aicorp.config import Settings
from aicorp.errors import Halted, NotFound, TurnAborted
from aicorp.governance.contracts import Reservation
from aicorp.models.budget import LedgerEntry, Usage
from aicorp.models.evals import EvalResult
from aicorp.models.events import Event, EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec, AgentStatus, OrgProposal, utcnow
from aicorp.models.run import Artifact, Run, RunStatus
from aicorp.runtime.fake_llm import FakeLLM, text, tool_call

__all__ = [
    "FakeLLM", "tool_call", "text", "InMemoryEventLog", "InMemoryStore",
    "PassGate", "FlatLedger", "MemKillSwitch",
]


class InMemoryEventLog:
    def __init__(self, lock: threading.RLock) -> None:
        self._lock = lock
        self._events: list[Event] = []
        self._hashes: list[tuple[int, str, str]] = []  # (seq, prev_hash, hash)

    def append(self, event: Event) -> Event:
        from aicorp.bus.hashchain import GENESIS, chain_hash

        with self._lock:
            e = event.model_copy(update={"seq": len(self._events) + 1})
            prev = next((h for (seq, _, h), ev in zip(reversed(self._hashes),
                                                       reversed(self._events), strict=True)
                         if ev.run_id == e.run_id), GENESIS)
            self._events.append(e)
            self._hashes.append((e.seq or 0, prev, chain_hash(prev, e)))
            return e

    def hashes(self, run_id: str) -> list[tuple[int, str | None, str | None]]:
        with self._lock:
            return [h for h, ev in zip(self._hashes, self._events, strict=True)
                    if ev.run_id == run_id]

    def emit(self, run_id: str, type: EventType, actor_id: str, *, target_id: str | None = None,
             payload: dict[str, Any] | None = None, tokens_in: int = 0, tokens_out: int = 0,
             cost_usd: float = 0.0, parent_event_id: str | None = None) -> Event:
        return self.append(Event(
            company_id=run_id, run_id=run_id, type=type, actor_id=actor_id, target_id=target_id,
            payload=payload or {}, tokens_in=tokens_in, tokens_out=tokens_out,
            cost_usd=cost_usd, parent_event_id=parent_event_id,
        ))

    def query(self, run_id: str | None = None, *, types: Sequence[EventType] | None = None,
              after_seq: int = 0, limit: int | None = None) -> list[Event]:
        with self._lock:
            out = [e for e in self._events
                   if (run_id is None or e.run_id == run_id)
                   and (types is None or e.type in types)
                   and (e.seq or 0) > after_seq]
        return out[:limit] if limit else out

    def subscribe(self, run_id: str, *, after_seq: int = 0, poll_interval_s: float = 0.5,
                  stop: Callable[[], bool] | None = None) -> Iterator[Event]:
        yield from self.query(run_id, after_seq=after_seq)


class InMemoryStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.events = InMemoryEventLog(self._lock)
        self.runs: dict[str, Run] = {}
        self.agents: dict[str, AgentSpec] = {}
        self.memos: dict[str, Memo] = {}
        self.ledger: list[LedgerEntry] = []
        self.artifacts: dict[str, Artifact] = {}
        self.templates: dict[str, dict[str, str | None]] = {}
        self.eval_results: list[EvalResult] = []

    # runs
    def create_run(self, run: Run) -> Run:
        self.runs[run.id] = run
        self.events.emit(run.id, EventType.RUN_STARTED, "owner",
                         payload={"goal": run.goal, "budget_usd": run.company_budget_usd,
                                  "template": run.template})
        return run

    def get_run(self, run_id: str) -> Run:
        if run_id not in self.runs:
            raise NotFound(run_id)
        return self.runs[run_id]

    def _update_run(self, run_id: str, **fields: Any) -> Run:
        r = self.get_run(run_id).model_copy(update=fields)
        self.runs[run_id] = r
        return r

    def set_run_status(self, run_id: str, status: RunStatus, *, actor_id: str,
                       reason: str | None = None) -> Run:
        terminal = status in ("finished", "failed", "halted")
        r = self._update_run(run_id, status=status, failure_reason=reason or self.get_run(run_id).failure_reason,
                             finished_at=utcnow() if terminal else None)
        if status == "finished":
            self.events.emit(run_id, EventType.RUN_FINISHED, actor_id, payload={"reason": reason})
        elif status in ("failed", "halted"):
            self.events.emit(run_id, EventType.RUN_FAILED, actor_id, payload={"status": status, "reason": reason})
        return r

    def approve_org(self, run_id: str, proposal: OrgProposal, *, actor_id: str) -> Run:
        r = self._update_run(run_id, approved_proposal=proposal, status="running")
        self.events.emit(run_id, EventType.ORG_APPROVED, actor_id, payload=proposal.model_dump())
        return r

    def declare_done(self, run_id: str, *, actor_id: str, summary: str) -> Run:
        r = self._update_run(run_id, done_declared=True)
        self.events.emit(run_id, EventType.RUN_DONE_DECLARED, actor_id, payload={"summary": summary})
        return r

    def clear_done(self, run_id: str) -> Run:
        return self._update_run(run_id, done_declared=False)

    def increment_tester_attempts(self, run_id: str) -> int:
        n = self.get_run(run_id).tester_attempts + 1
        self._update_run(run_id, tester_attempts=n)
        return n

    def set_killed(self, run_id: str, *, actor_id: str, reason: str) -> None:
        if self.get_run(run_id).killed:
            return
        self._update_run(run_id, killed=True)
        self.events.emit(run_id, EventType.KILLSWITCH_ENGAGED, actor_id, payload={"reason": reason})

    def is_killed(self, run_id: str) -> bool:
        return self.get_run(run_id).killed

    def list_runs(self) -> list[Run]:
        return list(self.runs.values())

    # agents
    def add_agent(self, spec: AgentSpec, *, actor_id: str) -> AgentSpec:
        if self.get_agent_by_name(spec.run_id, spec.name):
            raise ValueError(f"duplicate agent name {spec.name}")
        self.agents[spec.id] = spec
        self.events.emit(spec.run_id, EventType.AGENT_HIRED, actor_id, target_id=spec.id,
                         payload=spec.model_dump(include={"name", "role", "team", "parent_id",
                                 "reports_to", "tools", "model", "budget_usd", "depth", "protected"}))
        return spec

    def get_agent(self, agent_id: str) -> AgentSpec:
        if agent_id not in self.agents:
            raise NotFound(agent_id)
        return self.agents[agent_id]

    def get_agent_by_name(self, run_id: str, name: str) -> AgentSpec | None:
        return next((a for a in self.agents.values() if a.run_id == run_id and a.name == name), None)

    def list_agents(self, run_id: str, *, status: AgentStatus | None = None) -> list[AgentSpec]:
        return [a for a in self.agents.values()
                if a.run_id == run_id and (status is None or a.status == status)]

    def set_agent_status(self, agent_id: str, status: AgentStatus, *, actor_id: str,
                         reason: str = "") -> AgentSpec:
        old = self.get_agent(agent_id)
        a = old.model_copy(update={"status": status})
        self.agents[agent_id] = a
        if status == "active":
            et = EventType.AGENT_REACTIVATED if old.status == "idle" else None
        else:
            et = {"idle": EventType.AGENT_IDLE, "retired": EventType.AGENT_RETIRED}.get(status)
        if et:
            self.events.emit(a.run_id, et, actor_id, target_id=agent_id, payload={"reason": reason})
        return a

    def touch_agent(self, agent_id: str, superstep: int | None = None) -> None:
        upd: dict[str, Any] = {"last_active_at": utcnow()}
        if superstep is not None:
            upd["last_active_superstep"] = superstep
        self.agents[agent_id] = self.get_agent(agent_id).model_copy(update=upd)

    # V2
    def children_of(self, agent_id: str, *, include_retired: bool = False) -> list[AgentSpec]:
        return [a for a in self.agents.values()
                if a.parent_id == agent_id and (include_retired or a.status != "retired")]

    def set_agent_budget(self, agent_id: str, budget_usd: float, *, actor_id: str,
                         reason: str) -> AgentSpec:
        if budget_usd < 0:
            raise ValueError("budget_usd must be >= 0")
        with self._lock:
            old = self.get_agent(agent_id)
            a = old.model_copy(update={"budget_usd": budget_usd})
            self.agents[agent_id] = a
            self.events.emit(a.run_id, EventType.BUDGET_ALLOCATED, actor_id, target_id=agent_id,
                             payload={"name": a.name, "old": old.budget_usd, "new": budget_usd,
                                      "reason": reason})
        return a

    def set_agent_parent(self, agent_id: str, parent_id: str | None, *, reports_to: str,
                         actor_id: str, reason: str, new_depth: int | None = None) -> AgentSpec:
        with self._lock:
            old = self.get_agent(agent_id)
            a = old.model_copy(update={"parent_id": parent_id, "reports_to": reports_to})
            self.agents[agent_id] = a
            payload: dict[str, Any] = {"name": a.name, "old_parent_id": old.parent_id,
                                       "new_parent_id": parent_id, "reports_to": reports_to,
                                       "reason": reason}
            if new_depth is not None:
                payload["new_depth"] = new_depth
            self.events.emit(a.run_id, EventType.AGENT_REPARENTED, actor_id, target_id=agent_id,
                             payload=payload)
        return a

    def set_run_template(self, run_id: str, template: str, *, actor_id: str, reason: str) -> Run:
        r = self._update_run(run_id, template=template)
        self.events.emit(run_id, EventType.ORG_TEMPLATE_SELECTED, actor_id,
                         payload={"template": template, "reason": reason})
        return r

    def set_run_superstep(self, run_id: str, superstep: int) -> None:
        self._update_run(run_id, superstep=superstep)

    def set_hiring_frozen(self, run_id: str, frozen: bool, *, actor_id: str, reason: str) -> bool:
        with self._lock:
            if self.get_run(run_id).hiring_frozen == frozen:
                return False
            self._update_run(run_id, hiring_frozen=frozen)
            self.events.emit(run_id, EventType.FREEZE_ON if frozen else EventType.FREEZE_OFF,
                             actor_id, payload={"reason": reason})
        return True

    def raise_company_budget(self, run_id: str, add_usd: float, *, actor_id: str,
                             reason: str) -> Run:
        if not add_usd > 0:
            raise ValueError("add_usd must be > 0")
        with self._lock:
            old = self.get_run(run_id).company_budget_usd
            self._update_run(run_id, company_budget_usd=old + add_usd)
            self.events.emit(run_id, EventType.BUDGET_TOPPED_UP, actor_id, payload={
                "old_cap": old, "new_cap": old + add_usd, "added": add_usd, "reason": reason})
        return self.get_run(run_id)

    def save_template(self, name: str, yaml_text: str, *, run_id: str, actor_id: str) -> None:
        self.templates[name] = {"name": name, "yaml": yaml_text, "source_run_id": run_id,
                                "created_at": utcnow().isoformat()}
        self.events.emit(run_id, EventType.TEMPLATE_SAVED, actor_id, payload={"name": name})

    def get_template(self, name: str) -> str | None:
        t = self.templates.get(name)
        return None if t is None else t["yaml"]

    def list_templates(self) -> list[dict[str, str | None]]:
        return [{k: t[k] for k in ("name", "source_run_id", "created_at")}
                for _, t in sorted(self.templates.items())]

    def record_eval_result(self, result: EvalResult) -> EvalResult:
        self.eval_results.append(result)
        return result

    def list_eval_results(self, eval_run_id: str | None = None) -> list[EvalResult]:
        return [r for r in self.eval_results if eval_run_id in (None, r.eval_run_id)]

    # memos
    def send_memo(self, memo: Memo) -> Memo:
        self.memos[memo.id] = memo
        self.events.emit(memo.run_id, EventType.MEMO_SENT, memo.from_id, target_id=memo.to_id,
                         payload={"memo_id": memo.id, "kind": memo.kind, "subject": memo.subject,
                                  "body": memo.body, "artifact_refs": memo.artifact_refs,
                                  "thread_id": memo.thread_id,
                                  "requires_response": memo.requires_response})
        return memo

    def unread_memos(self, agent_id: str) -> list[Memo]:
        return sorted((m for m in self.memos.values() if m.to_id == agent_id and m.read_at is None),
                      key=lambda m: m.created_at)

    def mark_read(self, memo_id: str, *, reader_id: str) -> Memo:
        m = self.memos[memo_id]
        if m.read_at is not None:
            return m
        m = m.model_copy(update={"read_at": utcnow()})
        self.memos[memo_id] = m
        self.events.emit(m.run_id, EventType.MEMO_READ, reader_id, target_id=memo_id)
        return m

    def agents_with_unread(self, run_id: str) -> list[str]:
        targets = {m.to_id for m in self.memos.values() if m.run_id == run_id and m.read_at is None}
        return [a.id for a in self.list_agents(run_id, status="active") if a.id in targets]

    def list_memos(self, run_id: str) -> list[Memo]:
        return [m for m in self.memos.values() if m.run_id == run_id]

    # ledger
    def add_ledger_entry(self, entry: LedgerEntry) -> LedgerEntry:
        self.ledger.append(entry)
        self.events.emit(entry.run_id, EventType.BUDGET_CHARGED, entry.agent_id,
                         payload={"model": entry.model, "usd": entry.usd},
                         tokens_in=entry.tokens_in, tokens_out=entry.tokens_out, cost_usd=entry.usd)
        return entry

    def agent_spent(self, agent_id: str) -> float:
        return sum(e.usd for e in self.ledger if e.agent_id == agent_id)

    def run_spent(self, run_id: str) -> float:
        return sum(e.usd for e in self.ledger if e.run_id == run_id)

    def spend_by_agent(self, run_id: str) -> dict[str, float]:
        out: dict[str, float] = {}
        for e in self.ledger:
            if e.run_id == run_id:
                out[e.agent_id] = out.get(e.agent_id, 0.0) + e.usd
        return out

    # artifacts
    def record_artifact(self, artifact: Artifact) -> Artifact:
        self.artifacts[artifact.id] = artifact
        self.events.emit(artifact.run_id, EventType.ARTIFACT_WRITTEN, artifact.author_id,
                         payload={"artifact_id": artifact.id, "path": artifact.path,
                                  "sha256": artifact.sha256})
        return artifact

    def get_artifact(self, artifact_id: str) -> Artifact:
        if artifact_id not in self.artifacts:
            raise NotFound(artifact_id)
        return self.artifacts[artifact_id]

    def list_artifacts(self, run_id: str) -> list[Artifact]:
        return [a for a in self.artifacts.values() if a.run_id == run_id]


class MemKillSwitch:
    def __init__(self, store: InMemoryStore) -> None:
        self.store = store

    def engage(self, run_id: str, *, actor_id: str = "owner", reason: str = "") -> None:
        self.store.set_killed(run_id, actor_id=actor_id, reason=reason)

    def is_engaged(self, run_id: str) -> bool:
        return self.store.is_killed(run_id)


class FlatLedger:
    """Simple ledger: reservations under one lock, no warning/exceeded events."""

    def __init__(self, store: InMemoryStore, settings: Settings) -> None:
        self.store, self.settings = store, settings
        self._lock = threading.RLock()
        self._held: dict[str, Reservation] = {}
        self._exhausted: set[str] = set()  # agent and run ids refused by reserve()

    def cost_of(self, model: str, usage: Usage) -> float:
        p = self.settings.price_for(model)
        return (usage.tokens_in * p.input_per_mtok + usage.tokens_out * p.output_per_mtok) / 1e6

    def charge(self, run_id: str, agent_id: str, model: str, usage: Usage) -> LedgerEntry:
        with self._lock:
            return self.store.add_ledger_entry(LedgerEntry(
                run_id=run_id, agent_id=agent_id, model=model, tokens_in=usage.tokens_in,
                tokens_out=usage.tokens_out, usd=self.cost_of(model, usage)))

    def reserve(self, run_id: str, agent_id: str, usd: float) -> Reservation:
        with self._lock:
            held = list(self._held.values())
            agent = self.store.get_agent(agent_id)
            if self.agent_remaining(agent) - sum(r.usd for r in held if r.agent_id == agent_id) < usd:
                self._exhausted.add(agent_id)
                raise TurnAborted("agent_budget_exceeded")
            if self.company_remaining(run_id) - sum(r.usd for r in held if r.run_id == run_id) < usd:
                self._exhausted.add(run_id)
                raise Halted("company_budget_exceeded")
            r = Reservation(run_id=run_id, agent_id=agent_id, usd=usd)
            self._held[r.id] = r
            return r

    def settle(self, reservation: Reservation, model: str, usage: Usage) -> LedgerEntry:
        with self._lock:
            if self._held.pop(reservation.id, None) is None:
                raise ValueError("reservation is not outstanding")
            usd = self.cost_of(model, usage) if (usage.tokens_in or usage.tokens_out) else reservation.usd
            return self.store.add_ledger_entry(LedgerEntry(
                run_id=reservation.run_id, agent_id=reservation.agent_id, model=model,
                tokens_in=usage.tokens_in, tokens_out=usage.tokens_out, usd=usd))

    def release(self, reservation: Reservation) -> None:
        with self._lock:
            self._held.pop(reservation.id, None)

    def forget(self, run_id: str, agent_ids: list[str]) -> None:
        """Budget pause: after a top-up the run and its agents may work again."""
        with self._lock:
            self._exhausted.discard(run_id)
            self._exhausted.difference_update(agent_ids)

    def agent_remaining(self, spec: AgentSpec) -> float:
        r = spec.budget_usd - self.store.agent_spent(spec.id)
        return min(r, 0.0) if spec.id in self._exhausted else r

    def company_spent(self, run_id: str) -> float:
        return self.store.run_spent(run_id)

    def company_remaining(self, run_id: str) -> float:
        r = self.store.get_run(run_id).company_budget_usd - self.company_spent(run_id)
        return min(r, 0.0) if run_id in self._exhausted else r

    # V2: hierarchical budgets (team = sum of non-retired members' allocations).
    def team_spent(self, run_id: str, team: str) -> float:
        ids = {a.id for a in self.store.list_agents(run_id) if a.team == team}
        return sum(usd for aid, usd in self.store.spend_by_agent(run_id).items() if aid in ids)

    def team_budget(self, run_id: str, team: str) -> float:
        return sum(a.budget_usd for a in self.store.list_agents(run_id)
                   if a.team == team and a.status != "retired")


class PassGate:
    """Kill switch and budgets only, no extra events. For non-governance tests."""

    def __init__(self, store: InMemoryStore, ledger: FlatLedger) -> None:
        self.store, self.ledger = store, ledger

    def check(self, spec: AgentSpec) -> None:
        if self.store.is_killed(spec.run_id):
            raise Halted("killswitch")
        if self.store.get_agent(spec.id).status == "retired":
            raise TurnAborted("agent_retired")
        if self.ledger.agent_remaining(spec) <= 0:
            raise TurnAborted("agent_budget_exceeded")
        if self.ledger.company_remaining(spec.run_id) <= 0:
            raise Halted("company_budget_exceeded")
