"""Event model and event types. FROZEN CONTRACT (Phase 0). Part C 2.3.

The event log is the truth. Every state change appends one Event. Append only.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from aicorp.models.org import new_id, utcnow


class EventType(StrEnum):
    RUN_STARTED = "run.started"
    RUN_FINISHED = "run.finished"
    RUN_FAILED = "run.failed"
    RUN_DONE_DECLARED = "run.done_declared"  # builder's call: CEO's declare_done tool
    ORG_PROPOSED = "org.proposed"
    ORG_APPROVED = "org.approved"
    ORG_REJECTED = "org.rejected"  # builder's call: owner said no at human_gate
    AGENT_HIRED = "agent.hired"
    AGENT_RETIRED = "agent.retired"
    AGENT_IDLE = "agent.idle"
    MEMO_SENT = "memo.sent"
    MEMO_READ = "memo.read"
    LLM_CALL = "llm.call"
    TOOL_CALL = "tool.call"
    TOOL_DENIED = "tool.denied"
    ARTIFACT_WRITTEN = "artifact.written"
    TEST_STARTED = "test.started"
    TEST_VERDICT = "test.verdict"
    BUDGET_CHARGED = "budget.charged"
    BUDGET_WARNING = "budget.warning"
    BUDGET_EXCEEDED = "budget.exceeded"
    FREEZE_ON = "freeze.on"
    FREEZE_OFF = "freeze.off"
    MEETING_STARTED = "meeting.started"
    MEETING_MESSAGE = "meeting.message"
    MEETING_DECISION = "meeting.decision"
    HUMAN_INTERRUPT = "human.interrupt"
    HUMAN_REPLY = "human.reply"
    KILLSWITCH_ENGAGED = "killswitch.engaged"
    # V2 (builder's calls)
    BUDGET_ALLOCATED = "budget.allocated"  # an agent's budget changed (hire carve-out, retire refund)
    HR_REPORT = "hr.report"  # HR payroll report (a report, not a decision)
    TEMPLATE_SAVED = "template.saved"
    AGENT_REPARENTED = "agent.reparented"  # a retired manager's reports move up
    EVAL_HIDDEN_TESTS = "eval.hidden_tests"  # eval runner ran a task's hidden suite
    AGENT_REACTIVATED = "agent.reactivated"  # an idle agent got a memo and is active again
    # V3
    TEST_PREPARED = "test.prepared"  # tester wrote acceptance tests (visible + hidden) from the spec
    ORG_TEMPLATE_SELECTED = "org.template_selected"  # CEO picked a template for --template auto
    SANDBOX_STARTED = "sandbox.started"  # a run's container (or sandbox) came up
    SANDBOX_KILLED = "sandbox.killed"  # timeout / kill switch killed the container
    SANDBOX_CLOSED = "sandbox.closed"  # the run's container was removed at finish
    # V5
    LLM_FALLBACK = "llm.fallback"  # the primary model failed; the fallback model answered
    SECURITY_FLAGGED = "security.flagged"  # untrusted content looked like an injection attempt
    TOOL_APPROVAL_REQUESTED = "tool.approval_requested"  # a high-risk tool use needs the owner
    ALERT_RAISED = "alert.raised"  # spend / failure alert (observability)
    RUN_RESUMED = "run.resumed"  # a run continued from its checkpoint in a new process
    # V6
    JOB_QUEUED = "job.queued"  # an action (start / approve / say) was put on the run queue
    JOB_CLAIMED = "job.claimed"  # a worker process took the job (payload: job_id, worker_id)
    JOB_DONE = "job.done"  # the worker finished the job (payload: job_id, ok, error)
    ORG_FORECAST = "org.forecast"  # cost forecast for the proposed org, shown at approval
    HANDBOOK_ENTRY = "handbook.entry"  # a lesson learned, written at run end
    TEMPLATE_EXPORTED = "template.exported"  # a template written to a portable file
    TEMPLATE_IMPORTED = "template.imported"  # a template file imported (secrets scrubbed)
    ROUTING_APPLIED = "routing.applied"  # `aicorp routing apply` wrote <home>/routing.json
    # V7: per-agent sandboxes and the GitHub repo per project
    SANDBOX_LIMIT_HIT = "sandbox.limit_hit"  # a command hit a limit (cpu, memory, time, disk) and was killed
    SANDBOX_DESTROYED = "sandbox.destroyed"  # one agent's sandbox was destroyed (retire, stale, kill)
    SANDBOX_CHARGED = "sandbox.charged"  # sandbox runtime billed to an agent (payload: seconds, usd)
    REPO_CREATED = "repo.created"  # the CEO created the project repo
    REPO_BRANCH_CREATED = "repo.branch_created"
    REPO_PUSHED = "repo.pushed"  # a commit left the sandbox through repo_commit_push
    REPO_PR_OPENED = "repo.pr_opened"
    REPO_MERGED = "repo.merged"  # only after a passing tester verdict for the PR head
    REPO_DENIED = "repo.denied"  # a repo tool was refused (limits, no tester approval, ...)
    REPO_TOKEN_REVOKED = "repo.token_revoked"  # kill switch or run end: the project token is gone
    # GitHub backup (2026-12-03): AI Corp uploads the project to the owner's GitHub
    BACKUP_PUSHED = "backup.pushed"  # payload: repo, url, reason, sha, owner
    BACKUP_FAILED = "backup.failed"  # payload: repo, reason, error (scrubbed)
    # Work modes (2026-12-04, docs/superpowers/specs/2026-12-04-work-modes-design.md)
    RUN_MODE = "run.mode"  # payload: mode (project|tasks), style (one_shot|versions)
    STAGE_STARTED = "stage.started"  # a version starts: index (0-based), name
    STAGE_PASSED = "stage.passed"  # a version passed its tests: index, verdict_event_id
    TASK_ADDED = "task.added"  # task_id, title, spec, acceptance_criteria, added_by
    TASK_ASSIGNED = "task.assigned"  # task_id, agent_id, agent_name
    TASK_DONE = "task.done"  # task_id, agent_id, summary, commit
    TASK_VERDICT = "task.verdict"  # task_id, passed, failures, attempt, commit
    TASK_FAILED = "task.failed"  # task_id, reason (out of attempts)
    # Software factory (2026-12-06, docs/software-factory.md)
    RUN_FACTORY = "run.factory"  # payload: size (the run works as a software factory)
    TASK_REVIEWED = "task.reviewed"  # task_id, approved, reviews [..], attempt
    TASK_MERGED = "task.merged"  # task_id, sha, pr_number|None, tags
    TASK_CONFLICT = "task.conflict"  # task_id, files, fixer_id, fixer_name
    TASK_ESCALATED = "task.escalated"  # task_id, level (ceo|owner), reason, fingerprint
    TASK_SPEC_UPDATED = "task.spec_updated"  # task_id, text (appended to the spec)
    TASK_MERGE_REQUESTED = "task.merge_requested"  # task_id (the owner approves merges)
    TASK_MERGE_DECIDED = "task.merge_decided"  # task_id, approve, note
    AGENT_TOOLS_SET = "agent.tools_set"  # target agent; payload: name, tools, reason
    HANDOFF = "handoff"  # schema, from_id, to_id, task_id, data (a typed hand-over)

    # Agent voice (2026-12-04, docs/agent-voice-and-meetings.md)
    PERSONA_UPDATED = "persona.updated"  # payload: name, persona, reason (HR or the owner)
    AGENT_SAID = "agent.said"  # a memo's short human-voice line: room, speaker, text, memo_ids

    # Observability traces (2026-12-04, docs/observability.md): one unit of work by one
    # agent. The span id is the span.started event's id; events written inside the span
    # carry it in parent_event_id, and a nested span.started carries its parent span's id.
    SPAN_STARTED = "span.started"  # payload: name, agent_name, role, team, manager_id, ...
    SPAN_ENDED = "span.ended"  # parent_event_id = span id; payload: name, status, duration_ms

    # Local workspace folders (docs/local-workspace.md)
    WORKSPACE_CHANGED = "workspace.changed"  # payload: sha, changes [{action, path}], total, root, by
    WORKSPACE_HANDED_BACK = "workspace.handed_back"  # payload: branch, sha, source, base, reason
    WORKSPACE_DELETE_HELD = "workspace.delete_held"  # payload: paths, total, by (owner asked)
    WORKSPACE_DELETE_DECIDED = "workspace.delete_decided"  # payload: decision, paths, total, sha
    WORKSPACE_APPLIED = "workspace.applied"  # payload: target, sha, changes [{action, path}], total

    # LLM router (2026-12-05)
    RUN_TRIAGED = "run.triaged"  # payload: size, reason, source (llm|rules), brief{...}
    BUILDER_SESSION = "builder.session"  # a Claude Code builder turn: model, status, result


class Event(BaseModel):
    """One immutable fact. `seq` is assigned by the store on append (monotonic per DB);
    pass seq=None when appending."""

    id: str = Field(default_factory=new_id)
    seq: int | None = None
    ts: datetime = Field(default_factory=utcnow)
    company_id: str  # V1: same as run_id
    run_id: str
    type: EventType
    actor_id: str  # agent id, "owner" or "system"
    target_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)  # never put secrets here
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    parent_event_id: str | None = None
