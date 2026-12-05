"""SQLite implementation of bus.contracts.Store. S1 Data implements. Part C 2.3."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from aicorp.bus.event_log import SqliteEventLog
from aicorp.bus.sqlite_db import SqliteDb, now_iso, to_iso, to_json
from aicorp.errors import NotFound
from aicorp.models.budget import LedgerEntry
from aicorp.models.evals import EvalResult
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec, AgentStatus, OrgProposal
from aicorp.models.persona import Persona
from aicorp.models.run import Artifact, Run, RunStatus

_TERMINAL: tuple[str, ...] = ("finished", "failed", "halted")
_HIRED_FIELDS = {"name", "role", "team", "parent_id", "reports_to", "tools", "model",
                 "budget_usd", "depth", "protected", "persona"}



def _status_event(old: str, new: str) -> EventType | None:
    """Event for an agent status change: agent.idle, agent.retired, and agent.reactivated
    for idle -> active only (any other "active" write emits nothing)."""
    if new == "active":
        return EventType.AGENT_REACTIVATED if old == "idle" else None
    return {"idle": EventType.AGENT_IDLE, "retired": EventType.AGENT_RETIRED}.get(new)


def _run_from_row(row: sqlite3.Row) -> Run:
    proposal = row["approved_proposal_json"]
    return Run.model_validate({
        "id": row["id"],
        "goal": row["goal"],
        "template": row["template"],
        "company_budget_usd": row["company_budget_usd"],
        "status": row["status"],
        "killed": bool(row["killed"]),
        "approved_proposal": json.loads(proposal) if proposal else None,
        "done_declared": bool(row["done_declared"]),
        "tester_attempts": row["tester_attempts"],
        "superstep": row["superstep"],
        "hiring_frozen": bool(row["hiring_frozen"]),
        "failure_reason": row["failure_reason"],
        "created_at": row["created_at"],
        "finished_at": row["finished_at"],
    })


def _agent_from_row(row: sqlite3.Row) -> AgentSpec:
    return AgentSpec.model_validate({
        "id": row["id"],
        "run_id": row["run_id"],
        "name": row["name"],
        "role": row["role"],
        "team": row["team"],
        "parent_id": row["parent_id"],
        "reports_to": row["reports_to"],
        "system_prompt": row["system_prompt"],
        "tools": json.loads(row["tools_json"]),
        "model": row["model"],
        "budget_usd": row["budget_usd"],
        "can_hire": bool(row["can_hire"]),
        "max_children": row["max_children"],
        "depth": row["depth"],
        "protected": bool(row["protected"]),
        "status": row["status"],
        "created_at": row["created_at"],
        "last_active_at": row["last_active_at"],
        "last_active_superstep": row["last_active_superstep"],
        "persona": _persona(row),
    })


def hired_payload(spec: AgentSpec) -> dict[str, Any]:
    """agent.hired payload; `persona` only when the agent has one (older payloads stay)."""
    payload = spec.model_dump(include=_HIRED_FIELDS, mode="json")
    if payload.get("persona") is None:
        payload.pop("persona", None)
    return payload


def _persona(row: Any) -> dict[str, Any] | None:
    """The stored persona, or None (a row written before personas, or no persona)."""
    raw = row["persona_json"] if "persona_json" in row.keys() else None
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _memo_from_row(row: sqlite3.Row) -> Memo:
    return Memo.model_validate({
        "id": row["id"],
        "run_id": row["run_id"],
        "kind": row["kind"],
        "from_id": row["from_id"],
        "to_id": row["to_id"],
        "subject": row["subject"],
        "body": row["body"],
        "artifact_refs": json.loads(row["artifact_refs_json"]),
        "requires_response": bool(row["requires_response"]),
        "thread_id": row["thread_id"],
        "created_at": row["created_at"],
        "read_at": row["read_at"],
    })


def _artifact_from_row(row: sqlite3.Row) -> Artifact:
    return Artifact.model_validate(dict(row))


class SqliteStore:
    """Implements aicorp.bus.contracts.Store. Applies bus/schema.sql on open.

    `self.events` is a SqliteEventLog (bus/event_log.py) sharing this connection and lock.
    Every mutating method writes its row change and its event in one transaction.
    """

    def __init__(self, path: Path | str) -> None:
        self.db = SqliteDb(path)
        self.events = SqliteEventLog(self.db)

    def close(self) -> None:
        self.db.close()

    # ---- runs ---------------------------------------------------------------
    def create_run(self, run: Run) -> Run:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO runs (id, goal, template, company_budget_usd, status, killed, "
                "approved_proposal_json, done_declared, tester_attempts, failure_reason, "
                "created_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run.id, run.goal, run.template, run.company_budget_usd, run.status,
                    int(run.killed),
                    run.approved_proposal.model_dump_json() if run.approved_proposal else None,
                    int(run.done_declared), run.tester_attempts, run.failure_reason,
                    to_iso(run.created_at), to_iso(run.finished_at),
                ),
            )
            self.events.emit(run.id, EventType.RUN_STARTED, "owner",
                             payload={"goal": run.goal, "budget_usd": run.company_budget_usd,
                                      "template": run.template})
        return self.get_run(run.id)

    def get_run(self, run_id: str) -> Run:
        row = self.db.fetchone("SELECT * FROM runs WHERE id = ?", (run_id,))
        if row is None:
            raise NotFound(f"run {run_id}")
        return _run_from_row(row)

    def _update_run(self, run_id: str, **cols: Any) -> None:
        """UPDATE runs; call inside a transaction. Raises NotFound if no row."""
        assignments = ", ".join(f"{c} = ?" for c in cols)
        cur = self.db.conn.execute(f"UPDATE runs SET {assignments} WHERE id = ?",
                                   (*cols.values(), run_id))
        if cur.rowcount == 0:
            raise NotFound(f"run {run_id}")

    def set_run_status(
        self, run_id: str, status: RunStatus, *, actor_id: str, reason: str | None = None
    ) -> Run:
        terminal = status in _TERMINAL
        with self.db.transaction():
            current = self.get_run(run_id)
            self._update_run(
                run_id,
                status=status,
                failure_reason=reason or current.failure_reason,
                finished_at=now_iso() if terminal else None,
            )
            if status == "finished":
                self.events.emit(run_id, EventType.RUN_FINISHED, actor_id,
                                 payload={"reason": reason})
            elif status in ("failed", "halted"):
                self.events.emit(run_id, EventType.RUN_FAILED, actor_id,
                                 payload={"status": status, "reason": reason})
        return self.get_run(run_id)

    def approve_org(self, run_id: str, proposal: OrgProposal, *, actor_id: str) -> Run:
        with self.db.transaction():
            self._update_run(run_id, approved_proposal_json=proposal.model_dump_json(),
                             status="running")
            self.events.emit(run_id, EventType.ORG_APPROVED, actor_id,
                             payload=proposal.model_dump(mode="json"))
        return self.get_run(run_id)

    def declare_done(self, run_id: str, *, actor_id: str, summary: str) -> Run:
        with self.db.transaction():
            self._update_run(run_id, done_declared=1)
            self.events.emit(run_id, EventType.RUN_DONE_DECLARED, actor_id,
                             payload={"summary": summary})
        return self.get_run(run_id)

    def clear_done(self, run_id: str) -> Run:
        with self.db.transaction():
            self._update_run(run_id, done_declared=0)
        return self.get_run(run_id)

    def increment_tester_attempts(self, run_id: str) -> int:
        with self.db.transaction() as conn:
            cur = conn.execute(
                "UPDATE runs SET tester_attempts = tester_attempts + 1 WHERE id = ?", (run_id,))
            if cur.rowcount == 0:
                raise NotFound(f"run {run_id}")
            row = conn.execute("SELECT tester_attempts FROM runs WHERE id = ?",
                               (run_id,)).fetchone()
            return int(row["tester_attempts"])

    def set_killed(self, run_id: str, *, actor_id: str, reason: str) -> None:
        with self.db.transaction():
            # BEGIN IMMEDIATE holds the write lock, so two processes cannot both emit.
            if self.get_run(run_id).killed:
                return
            self._update_run(run_id, killed=1)
            self.events.emit(run_id, EventType.KILLSWITCH_ENGAGED, actor_id,
                             payload={"reason": reason})

    def is_killed(self, run_id: str) -> bool:
        # Autocommit connection: this SELECT reads the latest committed state on disk.
        row = self.db.fetchone("SELECT killed FROM runs WHERE id = ?", (run_id,))
        if row is None:
            raise NotFound(f"run {run_id}")
        return bool(row["killed"])

    def list_runs(self) -> list[Run]:
        return [_run_from_row(r) for r in self.db.fetchall("SELECT * FROM runs ORDER BY rowid")]

    # ---- agents -------------------------------------------------------------
    def add_agent(self, spec: AgentSpec, *, actor_id: str) -> AgentSpec:
        with self.db.transaction() as conn:
            if self.get_agent_by_name(spec.run_id, spec.name) is not None:
                raise ValueError(f"duplicate agent name {spec.name!r} in run {spec.run_id}")
            conn.execute(
                "INSERT INTO agents (id, run_id, name, role, team, parent_id, reports_to, "
                "system_prompt, tools_json, model, budget_usd, can_hire, max_children, depth, "
                "protected, status, created_at, last_active_at, last_active_superstep, "
                "persona_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    spec.id, spec.run_id, spec.name, spec.role, spec.team, spec.parent_id,
                    spec.reports_to, spec.system_prompt, to_json(spec.tools), spec.model,
                    spec.budget_usd, int(spec.can_hire), spec.max_children, spec.depth,
                    int(spec.protected), spec.status, to_iso(spec.created_at),
                    to_iso(spec.last_active_at), spec.last_active_superstep,
                    spec.persona.model_dump_json() if spec.persona else None,
                ),
            )
            self.events.emit(spec.run_id, EventType.AGENT_HIRED, actor_id, target_id=spec.id,
                             payload=hired_payload(spec))
        return self.get_agent(spec.id)

    def get_agent(self, agent_id: str) -> AgentSpec:
        row = self.db.fetchone("SELECT * FROM agents WHERE id = ?", (agent_id,))
        if row is None:
            raise NotFound(f"agent {agent_id}")
        return _agent_from_row(row)

    def get_agent_by_name(self, run_id: str, name: str) -> AgentSpec | None:
        row = self.db.fetchone("SELECT * FROM agents WHERE run_id = ? AND name = ?",
                               (run_id, name))
        return _agent_from_row(row) if row is not None else None

    def list_agents(self, run_id: str, *, status: AgentStatus | None = None) -> list[AgentSpec]:
        if status is None:
            rows = self.db.fetchall("SELECT * FROM agents WHERE run_id = ? ORDER BY rowid",
                                    (run_id,))
        else:
            rows = self.db.fetchall(
                "SELECT * FROM agents WHERE run_id = ? AND status = ? ORDER BY rowid",
                (run_id, status))
        return [_agent_from_row(r) for r in rows]

    def set_agent_status(
        self, agent_id: str, status: AgentStatus, *, actor_id: str, reason: str = ""
    ) -> AgentSpec:
        with self.db.transaction() as conn:
            agent = self.get_agent(agent_id)
            event_type = _status_event(agent.status, status)
            conn.execute("UPDATE agents SET status = ? WHERE id = ?", (status, agent_id))
            if event_type is not None:
                self.events.emit(agent.run_id, event_type, actor_id, target_id=agent_id,
                                 payload={"reason": reason})
        return self.get_agent(agent_id)

    def touch_agent(self, agent_id: str, superstep: int | None = None) -> None:
        with self.db.transaction() as conn:
            if superstep is None:
                cur = conn.execute("UPDATE agents SET last_active_at = ? WHERE id = ?",
                                   (now_iso(), agent_id))
            else:
                cur = conn.execute(
                    "UPDATE agents SET last_active_at = ?, last_active_superstep = ? WHERE id = ?",
                    (now_iso(), superstep, agent_id))
            if cur.rowcount == 0:
                raise NotFound(f"agent {agent_id}")

    # ---- V2: org and budgets ------------------------------------------------
    def children_of(self, agent_id: str, *, include_retired: bool = False) -> list[AgentSpec]:
        sql = "SELECT * FROM agents WHERE parent_id = ?"
        if not include_retired:
            sql += " AND status != 'retired'"
        return [_agent_from_row(r) for r in self.db.fetchall(sql + " ORDER BY rowid", (agent_id,))]

    def set_agent_budget(
        self, agent_id: str, budget_usd: float, *, actor_id: str, reason: str
    ) -> AgentSpec:
        if budget_usd < 0:
            raise ValueError("budget_usd must be >= 0")
        with self.db.transaction() as conn:
            agent = self.get_agent(agent_id)
            conn.execute("UPDATE agents SET budget_usd = ? WHERE id = ?", (budget_usd, agent_id))
            self.events.emit(agent.run_id, EventType.BUDGET_ALLOCATED, actor_id,
                             target_id=agent_id,
                             payload={"name": agent.name, "old": agent.budget_usd,
                                      "new": budget_usd, "reason": reason})
        return self.get_agent(agent_id)

    def set_agent_persona(
        self, agent_id: str, persona: Persona, *, actor_id: str, reason: str
    ) -> AgentSpec:
        with self.db.transaction() as conn:
            agent = self.get_agent(agent_id)
            conn.execute("UPDATE agents SET persona_json = ? WHERE id = ?",
                         (persona.model_dump_json(), agent_id))
            self.events.emit(agent.run_id, EventType.PERSONA_UPDATED, actor_id,
                             target_id=agent_id,
                             payload={"name": agent.name,
                                      "persona": persona.model_dump(mode="json"),
                                      "reason": reason})
        return self.get_agent(agent_id)

    def set_agent_tools(
        self, agent_id: str, tools: list[str], *, actor_id: str, reason: str
    ) -> AgentSpec:
        with self.db.transaction() as conn:
            agent = self.get_agent(agent_id)
            conn.execute("UPDATE agents SET tools_json = ? WHERE id = ?",
                         (to_json(list(tools)), agent_id))
            self.events.emit(agent.run_id, EventType.AGENT_TOOLS_SET, actor_id,
                             target_id=agent_id,
                             payload={"name": agent.name, "tools": list(tools),
                                      "reason": reason})
        return self.get_agent(agent_id)

    def set_agent_parent(
        self, agent_id: str, parent_id: str | None, *, reports_to: str, actor_id: str,
        reason: str,
        new_depth: int | None = None,
    ) -> AgentSpec:
        with self.db.transaction() as conn:
            agent = self.get_agent(agent_id)
            conn.execute("UPDATE agents SET parent_id = ?, reports_to = ? WHERE id = ?",
                         (parent_id, reports_to, agent_id))
            payload: dict[str, Any] = {
                "name": agent.name, "old_parent_id": agent.parent_id,
                "new_parent_id": parent_id, "reports_to": reports_to, "reason": reason}
            if new_depth is not None:
                payload["new_depth"] = new_depth
            self.events.emit(agent.run_id, EventType.AGENT_REPARENTED, actor_id,
                             target_id=agent_id, payload=payload)
        return self.get_agent(agent_id)

    def set_run_template(self, run_id: str, template: str, *, actor_id: str, reason: str) -> Run:
        with self.db.transaction():
            self._update_run(run_id, template=template)
            self.events.emit(run_id, EventType.ORG_TEMPLATE_SELECTED, actor_id,
                             payload={"template": template, "reason": reason})
        return self.get_run(run_id)

    def set_run_superstep(self, run_id: str, superstep: int) -> None:
        with self.db.transaction():
            self._update_run(run_id, superstep=superstep)

    def set_hiring_frozen(self, run_id: str, frozen: bool, *, actor_id: str, reason: str) -> bool:
        with self.db.transaction():
            if self.get_run(run_id).hiring_frozen == frozen:
                return False
            self._update_run(run_id, hiring_frozen=int(frozen))
            self.events.emit(run_id, EventType.FREEZE_ON if frozen else EventType.FREEZE_OFF,
                             actor_id, payload={"reason": reason})
        return True

    # ---- V2: templates and evals --------------------------------------------
    def save_template(self, name: str, yaml_text: str, *, run_id: str, actor_id: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO templates (name, yaml, source_run_id, created_at) "
                "VALUES (?, ?, ?, ?)", (name, yaml_text, run_id, now_iso()))
            self.events.emit(run_id, EventType.TEMPLATE_SAVED, actor_id, payload={"name": name})

    def get_template(self, name: str) -> str | None:
        row = self.db.fetchone("SELECT yaml FROM templates WHERE name = ?", (name,))
        return None if row is None else str(row["yaml"])

    def list_templates(self) -> list[dict[str, str | None]]:
        rows = self.db.fetchall(
            "SELECT name, source_run_id, created_at FROM templates ORDER BY name")
        return [dict(r) for r in rows]

    def record_eval_result(self, result: EvalResult) -> EvalResult:
        d = result.model_dump(mode="json")
        cols = list(d)
        with self.db.transaction() as conn:
            conn.execute(
                f"INSERT INTO eval_results ({', '.join(cols)}) "
                f"VALUES ({', '.join('?' for _ in cols)})",
                tuple(int(v) if isinstance(v, bool) else v for v in d.values()))
        return result

    def list_eval_results(self, eval_run_id: str | None = None) -> list[EvalResult]:
        if eval_run_id is None:
            rows = self.db.fetchall("SELECT * FROM eval_results ORDER BY rowid")
        else:
            rows = self.db.fetchall(
                "SELECT * FROM eval_results WHERE eval_run_id = ? ORDER BY rowid", (eval_run_id,))
        return [EvalResult.model_validate({**dict(r), "passed": bool(r["passed"])}) for r in rows]

    # ---- memos --------------------------------------------------------------
    def send_memo(self, memo: Memo) -> Memo:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO memos (id, run_id, kind, from_id, to_id, subject, body, "
                "artifact_refs_json, requires_response, thread_id, created_at, read_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    memo.id, memo.run_id, memo.kind, memo.from_id, memo.to_id, memo.subject,
                    memo.body, to_json(memo.artifact_refs), int(memo.requires_response),
                    memo.thread_id, to_iso(memo.created_at), to_iso(memo.read_at),
                ),
            )
            self.events.emit(memo.run_id, EventType.MEMO_SENT, memo.from_id, target_id=memo.to_id,
                             payload={"memo_id": memo.id, "kind": memo.kind,
                                      "subject": memo.subject, "body": memo.body,
                                      "artifact_refs": list(memo.artifact_refs),
                                      "thread_id": memo.thread_id,
                                      "requires_response": memo.requires_response})
        return self._get_memo(memo.id)

    def _get_memo(self, memo_id: str) -> Memo:
        row = self.db.fetchone("SELECT * FROM memos WHERE id = ?", (memo_id,))
        if row is None:
            raise NotFound(f"memo {memo_id}")
        return _memo_from_row(row)

    def unread_memos(self, agent_id: str) -> list[Memo]:
        rows = self.db.fetchall(
            "SELECT * FROM memos WHERE to_id = ? AND read_at IS NULL "
            "ORDER BY created_at, rowid", (agent_id,))
        return [_memo_from_row(r) for r in rows]

    def mark_read(self, memo_id: str, *, reader_id: str) -> Memo:
        with self.db.transaction() as conn:
            memo = self._get_memo(memo_id)
            if memo.read_at is not None:
                return memo
            conn.execute("UPDATE memos SET read_at = ? WHERE id = ?", (now_iso(), memo_id))
            self.events.emit(memo.run_id, EventType.MEMO_READ, reader_id, target_id=memo_id)
        return self._get_memo(memo_id)

    def agents_with_unread(self, run_id: str) -> list[str]:
        rows = self.db.fetchall(
            "SELECT a.id FROM agents a WHERE a.run_id = ? AND a.status = 'active' AND EXISTS "
            "(SELECT 1 FROM memos m WHERE m.to_id = a.id AND m.run_id = ? "
            "AND m.read_at IS NULL) ORDER BY a.rowid", (run_id, run_id))
        return [r["id"] for r in rows]

    def list_memos(self, run_id: str) -> list[Memo]:
        rows = self.db.fetchall("SELECT * FROM memos WHERE run_id = ? ORDER BY rowid", (run_id,))
        return [_memo_from_row(r) for r in rows]

    # ---- ledger -------------------------------------------------------------
    def add_ledger_entry(self, entry: LedgerEntry) -> LedgerEntry:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO ledger (id, run_id, agent_id, model, tokens_in, tokens_out, usd, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (entry.id, entry.run_id, entry.agent_id, entry.model, entry.tokens_in,
                 entry.tokens_out, entry.usd, to_iso(entry.created_at)),
            )
            self.events.emit(entry.run_id, EventType.BUDGET_CHARGED, entry.agent_id,
                             payload={"model": entry.model, "tokens_in": entry.tokens_in,
                                      "tokens_out": entry.tokens_out, "usd": entry.usd},
                             tokens_in=entry.tokens_in, tokens_out=entry.tokens_out,
                             cost_usd=entry.usd)
        return entry

    def agent_spent(self, agent_id: str) -> float:
        row = self.db.fetchone("SELECT COALESCE(SUM(usd), 0.0) AS s FROM ledger "
                               "WHERE agent_id = ?", (agent_id,))
        return float(row["s"]) if row is not None else 0.0

    def run_spent(self, run_id: str) -> float:
        row = self.db.fetchone("SELECT COALESCE(SUM(usd), 0.0) AS s FROM ledger "
                               "WHERE run_id = ?", (run_id,))
        return float(row["s"]) if row is not None else 0.0

    def spend_by_agent(self, run_id: str) -> dict[str, float]:
        rows = self.db.fetchall(
            "SELECT agent_id, SUM(usd) AS s FROM ledger WHERE run_id = ? "
            "GROUP BY agent_id ORDER BY MIN(rowid)", (run_id,))
        return {r["agent_id"]: float(r["s"]) for r in rows}

    # ---- artifacts ----------------------------------------------------------
    def record_artifact(self, artifact: Artifact) -> Artifact:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO artifacts (id, run_id, path, sha256, author_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (artifact.id, artifact.run_id, artifact.path, artifact.sha256,
                 artifact.author_id, to_iso(artifact.created_at)),
            )
            self.events.emit(artifact.run_id, EventType.ARTIFACT_WRITTEN, artifact.author_id,
                             payload={"artifact_id": artifact.id, "path": artifact.path,
                                      "sha256": artifact.sha256})
        return self.get_artifact(artifact.id)

    def get_artifact(self, artifact_id: str) -> Artifact:
        row = self.db.fetchone("SELECT * FROM artifacts WHERE id = ?", (artifact_id,))
        if row is None:
            raise NotFound(f"artifact {artifact_id}")
        return _artifact_from_row(row)

    def list_artifacts(self, run_id: str) -> list[Artifact]:
        rows = self.db.fetchall("SELECT * FROM artifacts WHERE run_id = ? ORDER BY rowid",
                                (run_id,))
        return [_artifact_from_row(r) for r in rows]
