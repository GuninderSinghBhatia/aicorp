"""Company facade used by the CLI. S3 Runtime implements. Part C 2.4.

RunReport and Company method signatures are FROZEN (S5 CLI depends on them).
"""

from __future__ import annotations

import logging
from typing import Any

from aicorp.runtime.checkpoint import open_checkpointer
from langgraph.types import Command
from pydantic import BaseModel, Field

from aicorp.errors import AicorpError
from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM, OrgProposal
from aicorp.models.run import Run, RunStatus, Verdict
from aicorp.roles import ceo as ceo_role
from aicorp.runtime import modes

from aicorp.roles import personas
from aicorp.runtime.graph import build_graph, graph_config
from aicorp.runtime.run_ops import end_run, latest_event, run_settings
from aicorp.services import Services

_log = logging.getLogger(__name__)


def _claude_code_builders(settings: Any) -> bool:
    from aicorp import claude_plan

    return (getattr(settings, "builder_engine", "classic") == "claude_code"
            and claude_plan.is_plan_model(settings.model_for_role("builder")))


class RunReport(BaseModel):
    run_id: str
    goal: str
    status: RunStatus
    awaiting_approval: bool
    proposal: OrgProposal | None = None  # pending proposal while awaiting approval, else approved
    verdict: Verdict | None = None  # latest test.verdict
    spent_usd: float
    cap_usd: float
    spend_by_agent: dict[str, float] = Field(default_factory=dict)  # agent NAME -> usd
    workspace: str
    failure_reason: str | None = None
    # V3: the interrupt the run is waiting on, if any: {"kind": "org_approval", ...} or
    # {"kind": "meeting", "meeting_id", "round", "transcript", ...}.
    pending: dict[str, Any] | None = None


class Company:
    """Owns the compiled graph and a SqliteSaver checkpointer at settings.checkpoint_path.
    thread_id == run_id. Safe to construct in a fresh process and resume a run."""

    def __init__(self, services: Services) -> None:
        self.services = services
        services.settings.ensure_dirs()
        # V5: SqliteSaver by default, PostgresSaver with a Postgres database_url.
        self.checkpointer, self._close_checkpointer = open_checkpointer(services.settings)
        self.graph = build_graph(services, self.checkpointer)

    def close(self) -> None:
        """Close the checkpoint connection (optional; releases the file on Windows)."""
        self._close_checkpointer()

    def start(
        self, goal: str, *, budget_usd: float | None = None, template: str = "code_company",
        run_id: str | None = None, mode: str = "project", style: str = "one_shot",
        folder: Any = None, attachments: list[str] | None = None,
    ) -> RunReport:
        """Create the run (store.create_run emits run.started), CEO agent and workspace,
        then run the graph until human_gate interrupts (awaiting_approval=True) or the run
        ends (e.g. halted during planning). V4: run_id lets a caller (the API) know the id
        before planning finishes; None = a fresh ULID. folder: where the run works on the
        owner's PC (a FolderChoice or its dict, docs/local-workspace.md); None = the
        default folder under <home>/workspaces. A folder that cannot be used raises
        FolderError before the run exists. attachments: ids of files the owner attached
        (aicorp.attachments); they go into the project as attachments/<name> in its first
        commit and the goal names them. A missing one raises AttachmentError first."""
        s = self.services
        attachments = list(attachments or [])
        if attachments:
            from aicorp import attachments as att

            att.validate(s.settings.home, attachments)
        if folder is not None:
            from aicorp.models.org import new_id
            from aicorp.workspace.local import FolderChoice, setup_run

            choice = FolderChoice.model_validate(folder)
            run_id = run_id or new_id()
            setup_run(s, run_id, goal, choice)
        cap = s.settings.limits.company_budget_usd if budget_usd is None else budget_usd
        if budget_usd is None and _claude_code_builders(s.settings):
            # A Claude Code build reads far more context than a chat turn; plan usage is
            # not billed per token, so the cap is only a runaway guard here.
            cap = max(cap, float(s.settings.claude_code_min_company_budget_usd))
        attached: list[str] = []
        if attachments:
            from aicorp.models.org import new_id

            run_id = run_id or new_id()
            # The folder first (an existing folder gets its copy), then the files into it.
            root = s.workspaces.create(run_id).root
            attached = att.place(s.settings.home, attachments, root)
            goal = goal + att.goal_note(attached)
        fields: dict[str, Any] = {"goal": goal, "template": template, "company_budget_usd": cap}
        if run_id is not None:
            fields["id"] = run_id
        run = s.store.create_run(Run(**fields))
        wm = modes.WorkMode(mode=mode, style=style).normalised()  # ValueError on bad values
        modes.record_mode(s, run.id, wm)
        ceo = ceo_role.ceo_agent_spec(run.id, run_settings(s.settings, run))
        ceo = ceo.model_copy(update={"tools": modes.tools_for_mode(ceo.role, ceo.tools, wm)})
        personas.hire(s.store, ceo, actor_id=SYSTEM)
        ws = s.workspaces.create(run.id)
        if attached:
            ws.commit("the owner's attached files", author=SYSTEM)
        initial: dict[str, Any] = {
            "run_id": run.id,
            "goal": goal,
            "phase": "planning",
            "superstep": 0,
            "pending_agent_ids": [],
            "last_verdict_id": None,
            "idle_nudges": 0,
            "turn_log": [],
            "meeting": None,
        }
        self._invoke(initial, run.id)
        return self.report(run.id)

    def approve(self, run_id: str, *, approved: bool = True, note: str = "") -> RunReport:
        """Resume human_gate with Command(resume={"approved": ..., "note": ...}) and run
        until the graph finishes. Rejected -> run failed with reason "rejected_by_owner"."""
        config = graph_config(self.services, run_id)
        self.services.store.get_run(run_id)  # raises NotFound for unknown runs
        if not self.graph.get_state(config).interrupts:
            raise AicorpError(f"run {run_id} is not awaiting approval")
        # Re-check the stored status right before resuming: a second `aicorp approve`
        # racing this one (or a run that already ended) must not resume the graph again.
        status = self.services.store.get_run(run_id).status
        if status != "awaiting_approval":
            raise AicorpError(f"run {run_id} is not awaiting approval (status: {status})")
        self._invoke(Command(resume={"approved": approved, "note": note}), run_id)
        return self.report(run_id)

    def respond(self, run_id: str, response: dict[str, Any]) -> RunReport:
        """V3: answer the pending interrupt and keep running until the next interrupt or the
        end. For a meeting seat: {"say": "..."} or {"skip": True}. Org approval keeps using
        approve() (it re-checks the run status)."""
        config = graph_config(self.services, run_id)
        self.services.store.get_run(run_id)  # NotFound for unknown runs
        pending = self._pending(run_id)
        if pending is None:
            raise AicorpError(f"run {run_id} is not waiting for the owner")
        if pending.get("kind") == "org_approval":
            return self.approve(run_id, approved=bool(response.get("approved", False)),
                                note=str(response.get("note", "")))
        if self.services.store.get_run(run_id).status in ("finished", "failed", "halted"):
            raise AicorpError(f"run {run_id} already ended")
        self._invoke(Command(resume=response), run_id)
        del config
        return self.report(run_id)

    def _pending(self, run_id: str) -> dict[str, Any] | None:
        try:
            ints = self.graph.get_state(graph_config(self.services, run_id)).interrupts
        except Exception:  # noqa: BLE001 - no checkpoint yet
            return None
        if not ints:
            return None
        value = ints[0].value
        return value if isinstance(value, dict) else {"kind": "unknown", "value": value}

    def _invoke(self, inp: Any, run_id: str) -> None:
        """Run the graph. An unexpected exception escaping a node (e.g. a provider 401)
        ends the run as failed with reason "runtime_error:<ExceptionType>" (end_run emits
        run.failed), so a run never stays non-terminal; the caller still gets a report."""
        try:
            self.graph.invoke(inp, graph_config(self.services, run_id))
        except Exception as exc:  # noqa: BLE001 - surface as a failed run, not a crash
            _log.exception("graph crashed for run %s", run_id, extra={"run_id": run_id})
            try:
                end_run(self.services, run_id, "failed", f"runtime_error:{type(exc).__name__}")
            except Exception:  # noqa: BLE001
                _log.exception("could not mark run %s failed", run_id, extra={"run_id": run_id})

    def report(self, run_id: str) -> RunReport:
        s = self.services
        run = s.store.get_run(run_id)
        proposal = run.approved_proposal
        if proposal is None:
            proposed = latest_event(s, run_id, EventType.ORG_PROPOSED)
            if proposed is not None:
                proposal = OrgProposal.model_validate(proposed.payload)
        verdict_evt = latest_event(s, run_id, EventType.TEST_VERDICT)
        verdict = Verdict.model_validate(verdict_evt.payload) if verdict_evt else None
        names = {a.id: a.name for a in s.store.list_agents(run_id)}
        spend = {names.get(aid, aid): usd for aid, usd in s.store.spend_by_agent(run_id).items()}
        try:
            workspace = str(s.workspaces.get(run_id).root)
        except Exception:  # noqa: BLE001 - the report must work even without a workspace
            from aicorp.workspace.manager import run_root

            workspace = str(run_root(s.settings, run_id))
        return RunReport(
            run_id=run.id,
            goal=run.goal,
            status=run.status,
            awaiting_approval=run.status == "awaiting_approval",
            proposal=proposal,
            verdict=verdict,
            spent_usd=s.ledger.company_spent(run_id),
            cap_usd=run.company_budget_usd,
            spend_by_agent=spend,
            workspace=workspace,
            failure_reason=run.failure_reason,
            pending=self._pending(run_id) if run.status not in ("finished", "failed", "halted") else None,
        )
