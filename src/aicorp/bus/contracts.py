"""Storage contracts: EventLog and Store. FROZEN CONTRACT (Phase 0). Part C 2.3.

Rules every implementation must follow:
- events are append-only: no UPDATE or DELETE on the events table, ever.
- Mutating Store methods append their own event IN THE SAME TRANSACTION as the row
  change (listed per method below). This puts "every state change emits an event" in one
  place. Callers must NOT emit those events again.
- Thread-safe: agent turns run in parallel threads inside one process. Kill switch writes
  come from another process (`aicorp kill`), so reads such as is_killed() must hit the DB.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from typing import Any, Protocol

from aicorp.models.budget import LedgerEntry
from aicorp.models.events import Event, EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec, AgentStatus, OrgProposal
from aicorp.models.run import Artifact, Run, RunStatus


class EventLog(Protocol):
    def append(self, event: Event) -> Event:
        """Persist and return the event with `seq` assigned."""
        ...

    def emit(
        self,
        run_id: str,
        type: EventType,
        actor_id: str,
        *,
        target_id: str | None = None,
        payload: dict[str, Any] | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: float = 0.0,
        parent_event_id: str | None = None,
    ) -> Event:
        """Convenience: build an Event (company_id = run_id in V1) and append it."""
        ...

    def query(
        self,
        run_id: str | None = None,
        *,
        types: Sequence[EventType] | None = None,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> list[Event]:
        """Events in seq order, filtered."""
        ...

    def subscribe(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        poll_interval_s: float = 0.5,
        stop: Callable[[], bool] | None = None,
    ) -> Iterator[Event]:
        """Yield new events as they arrive by polling the table by seq (V1). Ends when
        stop() returns True. Builder's call: sync iterator, not async, in V1."""
        ...


class Store(Protocol):
    events: EventLog

    # ---- runs ---------------------------------------------------------------
    def create_run(self, run: Run) -> Run:
        """Insert run. Emits run.started (actor "owner", payload: goal, budget, template)."""
        ...

    def get_run(self, run_id: str) -> Run:
        """Raises aicorp.errors.NotFound."""
        ...

    def set_run_status(
        self, run_id: str, status: RunStatus, *, actor_id: str, reason: str | None = None
    ) -> Run:
        """Emits run.finished for "finished"; run.failed (payload: status, reason) for
        "failed" and "halted"; no event for non-terminal statuses (those transitions are
        covered by org.proposed / org.approved). Sets finished_at on terminal statuses."""
        ...

    def approve_org(self, run_id: str, proposal: OrgProposal, *, actor_id: str) -> Run:
        """Freeze the approved proposal on the run, status -> "running".
        Emits org.approved (payload: proposal as dict)."""
        ...

    def declare_done(self, run_id: str, *, actor_id: str, summary: str) -> Run:
        """done_declared = True. Emits run.done_declared (payload: summary)."""
        ...

    def clear_done(self, run_id: str) -> Run:
        """done_declared = False after a failed verdict. No event (test.verdict covers it)."""
        ...

    def increment_tester_attempts(self, run_id: str) -> int:
        """Returns the new count. No event (test.started covers it)."""
        ...

    def set_killed(self, run_id: str, *, actor_id: str, reason: str) -> None:
        """killed = True. Emits killswitch.engaged (payload: reason). Idempotent: a second
        call emits nothing."""
        ...

    def is_killed(self, run_id: str) -> bool:
        """Fresh DB read (the kill may come from another process)."""
        ...

    def list_runs(self) -> list[Run]: ...

    # ---- agents -------------------------------------------------------------
    def add_agent(self, spec: AgentSpec, *, actor_id: str) -> AgentSpec:
        """Emits agent.hired (payload: name, role, team, parent_id, reports_to, tools,
        model, budget_usd, depth, protected). Name must be unique within the run
        (raises ValueError otherwise)."""
        ...

    def get_agent(self, agent_id: str) -> AgentSpec:
        """Raises NotFound."""
        ...

    def get_agent_by_name(self, run_id: str, name: str) -> AgentSpec | None: ...

    def list_agents(self, run_id: str, *, status: AgentStatus | None = None) -> list[AgentSpec]:
        """In creation order."""
        ...

    def set_agent_status(
        self, agent_id: str, status: AgentStatus, *, actor_id: str, reason: str = ""
    ) -> AgentSpec:
        """Emits agent.idle or agent.retired; no event when set back to "active"."""
        ...

    def touch_agent(self, agent_id: str) -> None:
        """last_active_at = now. No event (llm.call already records activity)."""
        ...

    # ---- memos --------------------------------------------------------------
    def send_memo(self, memo: Memo) -> Memo:
        """Emits memo.sent (actor from_id, target to_id, payload: memo_id, kind, subject,
        body, artifact_refs, thread_id, requires_response)."""
        ...

    def unread_memos(self, agent_id: str) -> list[Memo]:
        """Oldest first."""
        ...

    def mark_read(self, memo_id: str, *, reader_id: str) -> Memo:
        """Sets read_at. Emits memo.read. No-op (no event) if already read."""
        ...

    def agents_with_unread(self, run_id: str) -> list[str]:
        """Ids of ACTIVE agents with at least one unread memo, in agent creation order."""
        ...

    def list_memos(self, run_id: str) -> list[Memo]: ...

    # ---- ledger -------------------------------------------------------------
    def add_ledger_entry(self, entry: LedgerEntry) -> LedgerEntry:
        """Emits budget.charged (actor agent_id, payload: model, tokens and usd, plus
        tokens_in/tokens_out/cost_usd columns set on the event)."""
        ...

    def agent_spent(self, agent_id: str) -> float: ...

    def run_spent(self, run_id: str) -> float: ...

    def spend_by_agent(self, run_id: str) -> dict[str, float]:
        """agent_id -> usd."""
        ...

    # ---- artifacts ----------------------------------------------------------
    def record_artifact(self, artifact: Artifact) -> Artifact:
        """Emits artifact.written (actor author_id, payload: artifact_id, path, sha256)."""
        ...

    def get_artifact(self, artifact_id: str) -> Artifact: ...

    def list_artifacts(self, run_id: str) -> list[Artifact]: ...
