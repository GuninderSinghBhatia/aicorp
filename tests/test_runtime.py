"""Runtime (S3) tests: the company graph end to end with fakes.

Roles, tools and workspace are built in parallel by S4, so this file monkeypatches the
role functions and supplies a tiny ToolRegistry and WorkspaceManager of its own.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from pydantic import BaseModel

from aicorp.config import Settings
from aicorp.errors import AicorpError, NotFound, ToolDenied
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec, OrgProposal
from aicorp.models.run import Run, Verdict
from aicorp.roles import ceo as ceo_role
from aicorp.roles import prompts as prompts_role
from aicorp.roles import tester as tester_role
from aicorp.runtime.company import Company
from aicorp.runtime.llm import governed_call
from aicorp.services import Services
from aicorp.tools.base import ROLE_TOOLS, ToolContext, ToolResult
from tests.fakes import FakeLLM, FlatLedger, InMemoryStore, MemKillSwitch, PassGate, text, tool_call

# --------------------------------------------------------------------------------------
# Fake workspace and tool registry
# --------------------------------------------------------------------------------------


class FakeWorkspace:
    def __init__(self, run_id: str, root: Path) -> None:
        self.run_id, self.root = run_id, root
        self.files: dict[str, str] = {}
        self.commits: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def list_files(self) -> list[str]:
        with self._lock:
            return sorted(self.files)

    def write_text(self, rel_path: str, content: str) -> str:
        with self._lock:
            self.files[rel_path] = content
        return "sha"

    def commit(self, message: str, *, author: str) -> str | None:
        with self._lock:
            self.commits.append((author, message))
        return "abc123"


class FakeWorkspaceManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.spaces: dict[str, FakeWorkspace] = {}

    def create(self, run_id: str) -> FakeWorkspace:
        return self.spaces.setdefault(
            run_id, FakeWorkspace(run_id, self.settings.workspaces_dir / run_id)
        )

    def get(self, run_id: str) -> FakeWorkspace:
        if run_id not in self.spaces:
            raise NotFound(run_id)
        return self.spaces[run_id]


class SendMemoArgs(BaseModel):
    to: str
    kind: str = "status"
    subject: str = ""
    body: str = ""


class WriteArgs(BaseModel):
    path: str
    content: str


class DoneArgs(BaseModel):
    summary: str = ""


class NoArgs(BaseModel):
    pass


def _send_memo(ctx: ToolContext, a: SendMemoArgs) -> str:
    target = ctx.services.store.get_agent_by_name(ctx.run_id, a.to)
    if target is None:
        raise ToolDenied(f"no agent named {a.to}")
    ctx.services.store.send_memo(Memo(run_id=ctx.run_id, kind=a.kind, from_id=ctx.agent.id,  # type: ignore[arg-type]
                                      to_id=target.id, subject=a.subject, body=a.body))
    return "sent"


def _write_file(ctx: ToolContext, a: WriteArgs) -> str:
    ctx.services.workspaces.get(ctx.run_id).write_text(a.path, a.content)
    return "written"


def _declare_done(ctx: ToolContext, a: DoneArgs) -> str:
    ctx.services.store.declare_done(ctx.run_id, actor_id=ctx.agent.id, summary=a.summary)
    return "declared"


def _engage_kill(ctx: ToolContext, a: NoArgs) -> str:
    ctx.services.killswitch.engage(ctx.run_id, actor_id="owner", reason="test kill")
    return "killed"


FAKE_TOOLS: dict[str, tuple[type[BaseModel], Callable[[ToolContext, Any], str]]] = {
    "send_memo": (SendMemoArgs, _send_memo),
    "write_file": (WriteArgs, _write_file),
    "declare_done": (DoneArgs, _declare_done),
    "engage_kill": (NoArgs, _engage_kill),
}


class FakeToolRegistry:
    def schemas_for(self, agent: AgentSpec) -> list[dict[str, Any]]:
        return [{"type": "function", "function": {"name": n, "description": n,
                                                  "parameters": FAKE_TOOLS[n][0].model_json_schema()}}
                for n in agent.tools if n in FAKE_TOOLS]

    def specs_for(self, agent: AgentSpec) -> list[Any]:
        return []

    def execute(self, ctx: ToolContext, name: str, args: dict[str, Any]) -> ToolResult:
        store = ctx.services.store
        ctx.services.gate.check(ctx.agent)
        if name not in ctx.agent.tools or name not in FAKE_TOOLS:
            store.events.emit(ctx.run_id, EventType.TOOL_DENIED, ctx.agent.id, payload={"tool": name})
            return ToolResult(ok=False, output=f"tool {name} not allowed")
        model, handler = FAKE_TOOLS[name]
        try:
            out = handler(ctx, model(**args))
        except ToolDenied as exc:
            store.events.emit(ctx.run_id, EventType.TOOL_DENIED, ctx.agent.id, payload={"tool": name})
            return ToolResult(ok=False, output=str(exc))
        store.events.emit(ctx.run_id, EventType.TOOL_CALL, ctx.agent.id,
                          payload={"tool": name, "ok": True})
        return ToolResult(ok=True, output=out)


# --------------------------------------------------------------------------------------
# Fake roles (monkeypatched over aicorp.roles.*)
# --------------------------------------------------------------------------------------


def _spec(run_id: str, settings: Settings, name: str, role: str, *, tools: list[str],
          budget: float, depth: int, reports_to: str = "owner", parent_id: str | None = None,
          protected: bool = False) -> AgentSpec:
    return AgentSpec(run_id=run_id, name=name, role=role, team="eng", parent_id=parent_id,
                     reports_to=reports_to, system_prompt=f"You are the {role}.", tools=tools,
                     model=settings.model_for_role(role), budget_usd=budget, depth=depth,
                     protected=protected)


def fake_ceo_agent_spec(run_id: str, settings: Settings) -> AgentSpec:
    return _spec(run_id, settings, "ceo", "ceo", tools=ROLE_TOOLS["ceo"],
                 budget=settings.limits.company_budget_usd * 0.3, depth=0)


def fake_tester_agent_spec(run_id: str, settings: Settings, template: object = None) -> AgentSpec:
    return _spec(run_id, settings, "tester", "tester", tools=ROLE_TOOLS["tester"],
                 budget=settings.limits.company_budget_usd * 0.2, depth=0, protected=True)


def fake_team_agent_specs(run_id: str, proposal: OrgProposal, ceo: AgentSpec,
                          settings: Settings) -> list[AgentSpec]:
    return [_spec(run_id, settings, r.name, r.role, tools=r.tools, budget=r.budget_usd, depth=1,
                  reports_to=ceo.id, parent_id=ceo.id) for r in proposal.roles]


def fake_build_plan_messages(goal: str, template: dict[str, Any]) -> list[BaseMessage]:
    return [SystemMessage(content="plan"), HumanMessage(content=f"PLAN: {goal}")]


def fake_parse_proposal(message: AIMessage, template: Any = None) -> OrgProposal:
    for tc in message.tool_calls:
        if tc["name"] == "propose_org":
            return OrgProposal(**tc["args"])
    raise ValueError("no propose_org call")


def fake_build_turn_messages(agent: AgentSpec, run: Run, inbox: list[Memo],
                             workspace_files: list[str], budget_remaining_usd: float,
                             roster: list[AgentSpec]) -> list[BaseMessage]:
    lines = [f"{m.kind}|{m.from_id}|{m.subject}" for m in inbox]
    return [SystemMessage(content=f"You are {agent.name}"),
            HumanMessage(content="INBOX\n" + "\n".join(lines))]


def _proposal(*names: str, extra_tools: dict[str, list[str]] | None = None) -> dict[str, Any]:
    extra = extra_tools or {}
    roles = [{"name": n, "role": n, "system_prompt": f"You are the {n}.",
              "tools": ROLE_TOOLS.get(n, ROLE_TOOLS["builder"]) + extra.get(n, []),
              "budget_usd": 0.2} for n in names]
    return {"roles": roles, "spec": "A todo CLI.", "acceptance_criteria": ["add works"],
            "test_command": "pytest"}


# --------------------------------------------------------------------------------------
# Scripted agent "brains" (FakeLLM callables): decide from the turn's messages.
# --------------------------------------------------------------------------------------


_FINAL_PAYROLL = {EventType.LLM_CALL, EventType.BUDGET_CHARGED, EventType.HR_REPORT}


def _ends_with(types: list[EventType], terminal: EventType) -> bool:
    """The run's terminal event, followed only by the final HR payroll report (V2 fix:
    finish writes it after the run ended: its llm.call, budget.charged and hr.report)."""
    i = len(types) - 1 - types[::-1].index(terminal)
    tail = [t for t in types[i + 1:] if t != EventType.ALERT_RAISED]  # V5 run-failure alert
    return set(tail) <= _FINAL_PAYROLL and (not tail or tail[-1] == EventType.HR_REPORT)


def _inbox(messages: Sequence[BaseMessage]) -> str:
    return next((str(m.content) for m in messages if isinstance(m, HumanMessage)), "")


def _after_tools(messages: Sequence[BaseMessage]) -> bool:
    return bool(messages) and isinstance(messages[-1], ToolMessage)


def make_ceo(proposal: dict[str, Any], *, delegate_to: Sequence[str] = ("builder",),
             idle: bool = False, bad_plans: int = 0) -> Callable[[AgentSpec, Sequence[BaseMessage]], AIMessage]:
    state = {"bad": bad_plans}

    def brain(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
        inbox = _inbox(messages)
        if inbox.startswith("PLAN:") or "previous reply was not a valid" in inbox \
                or any("previous reply" in str(m.content) for m in messages):
            if state["bad"] > 0:
                state["bad"] -= 1
                return text("Here is my plan in prose.")
            return tool_call("propose_org", proposal)
        if _after_tools(messages) or idle:
            return text("ok")
        if "task|owner" in inbox:
            first, *rest = [("send_memo", {"to": n, "kind": "task", "subject": "build it",
                                           "body": "please"}) for n in delegate_to]
            return tool_call(first[0], first[1], *rest)
        return tool_call("declare_done", {"summary": "done"})

    return brain


def make_worker(*, before: Callable[[], None] | None = None) -> Callable[[AgentSpec, Sequence[BaseMessage]], AIMessage]:
    def brain(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
        if _after_tools(messages):
            return text("finished")
        if before:
            before()
        return tool_call("write_file", {"path": f"{agent.name}.py", "content": "x = 1"},
                         ("send_memo", {"to": "ceo", "kind": "status", "subject": "done",
                                        "body": f"{agent.name} done"}))
    return brain


# --------------------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------------------


@dataclass
class Harness:
    services: Services
    llm: FakeLLM
    store: InMemoryStore
    verdicts: list[bool] = field(default_factory=list)
    companies: list[Company] = field(default_factory=list)

    def company(self) -> Company:
        c = Company(self.services)
        self.companies.append(c)
        return c

    def script(self, key: str, brain: Callable[..., AIMessage], n: int = 100) -> None:
        self.llm.add(key, *([brain] * n))

    def types(self, run_id: str) -> list[EventType]:
        """Company-state event types in order. Span bookkeeping (span.started / span.ended,
        docs/observability.md) is left out: a span may close after the run's terminal event."""
        return [e.type for e in self.store.events.query(run_id)
                if e.type not in (EventType.SPAN_STARTED, EventType.SPAN_ENDED)]

    def events(self, run_id: str, t: EventType) -> list[Any]:
        return self.store.events.query(run_id, types=[t])


@pytest.fixture
def h(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Any:
    store = InMemoryStore()
    ledger = FlatLedger(store, settings)
    llm = FakeLLM()
    services = Services(settings=settings, store=store, ledger=ledger,
                        gate=PassGate(store, ledger), killswitch=MemKillSwitch(store),
                        llm=llm, tools=FakeToolRegistry(),  # type: ignore[arg-type]
                        workspaces=FakeWorkspaceManager(settings))  # type: ignore[arg-type]
    harness = Harness(services=services, llm=llm, store=store)

    def fake_run_tester(services: Services, run_id: str) -> Verdict:
        st = services.store
        attempt = st.increment_tester_attempts(run_id)
        tester = next(a for a in st.list_agents(run_id) if a.role == "tester")
        ceo = next(a for a in st.list_agents(run_id) if a.role == "ceo")
        st.events.emit(run_id, EventType.TEST_STARTED, tester.id, payload={"attempt": attempt})
        governed_call(services, tester, [HumanMessage(content="review")], [])
        passed = harness.verdicts.pop(0) if harness.verdicts else True
        v = Verdict(passed=passed, exit_code=0 if passed else 1, test_command="pytest",
                    output_tail="1 passed" if passed else "1 failed", review_passed=passed,
                    failures=[] if passed else ["add is broken"], attempt=attempt)
        st.events.emit(run_id, EventType.TEST_VERDICT, tester.id, payload=v.model_dump())
        st.send_memo(Memo(run_id=run_id, kind="review", from_id=tester.id, to_id=ceo.id,
                          subject="verdict", body="passed" if passed else "failed"))
        return v

    monkeypatch.setattr(ceo_role, "propose_org_tool_schema",
                        lambda: {"type": "function", "function": {"name": "propose_org",
                                 "description": "x", "parameters": OrgProposal.model_json_schema()}})
    monkeypatch.setattr(ceo_role, "load_template", lambda name: {"name": name})
    monkeypatch.setattr(ceo_role, "ceo_agent_spec", fake_ceo_agent_spec)
    monkeypatch.setattr(ceo_role, "tester_agent_spec", fake_tester_agent_spec)
    monkeypatch.setattr(ceo_role, "team_agent_specs", fake_team_agent_specs)
    monkeypatch.setattr(ceo_role, "build_plan_messages", fake_build_plan_messages)
    monkeypatch.setattr(ceo_role, "parse_proposal", fake_parse_proposal)
    monkeypatch.setattr(prompts_role, "build_turn_messages", fake_build_turn_messages)
    monkeypatch.setattr(tester_role, "run_tester", fake_run_tester)
    yield harness
    for c in harness.companies:
        c.close()


def _happy_scripts(h: Harness, **ceo_kwargs: Any) -> None:
    h.script("ceo", make_ceo(_proposal("planner", "builder", "fixer"), **ceo_kwargs))
    h.script("builder", make_worker())
    h.script("planner", make_worker())


# --------------------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------------------


def test_happy_path_start_interrupt_approve_finish(h: Harness) -> None:
    _happy_scripts(h)
    company = h.company()
    rep = company.start("Build a todo CLI")
    assert rep.status == "awaiting_approval" and rep.awaiting_approval
    assert rep.proposal is not None and [r.name for r in rep.proposal.roles] == ["planner", "builder", "fixer"]
    run_id = rep.run_id
    assert h.types(run_id)[:4] == [EventType.RUN_STARTED, EventType.AGENT_HIRED,
                                   EventType.LLM_CALL, EventType.BUDGET_CHARGED]
    assert len(h.events(run_id, EventType.ORG_PROPOSED)) == 1
    assert len(h.events(run_id, EventType.HUMAN_INTERRUPT)) == 1

    rep = company.approve(run_id, note="looks good")
    assert rep.status == "finished" and not rep.awaiting_approval
    assert rep.failure_reason is None
    assert rep.verdict is not None and rep.verdict.passed and rep.verdict.attempt == 1
    # the interrupt event was not duplicated when human_gate re-ran on resume
    assert len(h.events(run_id, EventType.HUMAN_INTERRUPT)) == 1
    reply = h.events(run_id, EventType.HUMAN_REPLY)
    assert [e.payload for e in reply] == [{"approved": True, "note": "looks good"}]
    assert len(h.events(run_id, EventType.ORG_APPROVED)) == 1
    hired = {e.payload["name"]: e.payload for e in h.events(run_id, EventType.AGENT_HIRED)}
    assert set(hired) == {"ceo", "planner", "builder", "fixer", "tester", "hr"}
    tester = hired["tester"]
    assert tester["protected"] and tester["parent_id"] is None and tester["reports_to"] == "owner"
    types = h.types(run_id)
    assert EventType.RUN_DONE_DECLARED in types and EventType.TEST_VERDICT in types
    assert _ends_with(types, EventType.RUN_FINISHED)
    # the owner's task memo reached the CEO and was read
    task = next(m for m in h.store.list_memos(run_id) if m.from_id == "owner")
    assert task.kind == "task" and "A todo CLI." in task.body and task.read_at is not None
    # spend report uses agent names and adds up
    assert set(rep.spend_by_agent) >= {"ceo", "builder", "tester"}
    assert rep.spent_usd == pytest.approx(sum(rep.spend_by_agent.values()))
    assert rep.cap_usd == 1.0
    ws = h.services.workspaces.get(run_id)  # type: ignore[attr-defined]
    assert rep.workspace == str(ws.root)
    assert "builder.py" in ws.files
    authors = [a for a, _ in ws.commits]
    assert "builder" in authors and authors[-1] == "system"
    # the tester never takes a turn through the dispatcher
    assert not any(name == "tester" and msgs and "INBOX" in _inbox(msgs)
                   for name, msgs, _ in h.llm.calls)
    # nobody idle needed nudging
    assert not [m for m in h.store.list_memos(run_id) if m.from_id == "system"]


def test_rejection_fails_run(h: Harness) -> None:
    _happy_scripts(h)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    rep = company.approve(run_id, approved=False, note="too big")
    assert rep.status == "failed" and rep.failure_reason == "rejected_by_owner"
    assert [e.payload for e in h.events(run_id, EventType.ORG_REJECTED)] == [{"note": "too big"}]
    assert not h.events(run_id, EventType.ORG_APPROVED)
    assert {a.name for a in h.store.list_agents(run_id)} == {"ceo"}
    assert [t for t in h.types(run_id) if t != EventType.ALERT_RAISED][-1] == EventType.RUN_FAILED
    assert rep.proposal is not None  # still shows what was rejected


def test_approve_twice_or_unknown_run_raises(h: Harness) -> None:
    _happy_scripts(h)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    company.approve(run_id)
    with pytest.raises(AicorpError):
        company.approve(run_id)
    with pytest.raises(NotFound):
        company.approve("nope")


def test_approve_from_fresh_company_instance(h: Harness) -> None:
    _happy_scripts(h)
    first = h.company()
    run_id = first.start("Build a todo CLI").run_id
    first.close()
    second = h.company()  # new graph + new checkpointer connection on the same files
    assert second.report(run_id).awaiting_approval
    rep = second.approve(run_id)
    assert rep.status == "finished"
    assert len(h.events(run_id, EventType.HUMAN_INTERRUPT)) == 1
    assert len(h.events(run_id, EventType.ORG_PROPOSED)) == 1  # ceo_plan did not re-run


def test_kill_mid_run_stops_before_next_llm_call(h: Harness) -> None:
    h.script("ceo", make_ceo(_proposal("builder", extra_tools={"builder": ["engage_kill"]})))
    builder_brain_calls = []

    def builder(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
        builder_brain_calls.append(1)
        return tool_call("engage_kill", {})

    h.script("builder", builder)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    rep = company.approve(run_id)
    assert rep.status == "halted" and rep.failure_reason == "killswitch"
    assert len(builder_brain_calls) == 1
    kill = h.events(run_id, EventType.KILLSWITCH_ENGAGED)[0]
    later = [e for e in h.store.events.query(run_id, types=[EventType.LLM_CALL])
             if (e.seq or 0) > (kill.seq or 0)]
    assert later == []
    failed = h.events(run_id, EventType.RUN_FAILED)
    assert [e.payload for e in failed] == [{"status": "halted", "reason": "killswitch"}]


def test_kill_during_approval_wait_halts_on_resume(h: Harness) -> None:
    _happy_scripts(h)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    calls_before = len(h.llm.calls)
    h.services.killswitch.engage(run_id, reason="owner changed mind")
    rep = company.approve(run_id)
    assert rep.status == "halted" and rep.failure_reason == "killswitch"
    assert len(h.llm.calls) == calls_before


def test_company_cap_halts_run_as_failed(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    _happy_scripts(h)
    # agent budgets above the company cap, so only the company cap can stop the run
    monkeypatch.setattr(ceo_role, "ceo_agent_spec", lambda run_id, s: fake_ceo_agent_spec(
        run_id, s).model_copy(update={"budget_usd": 1.0}))
    # Reservations hold the worst case (input estimate + max_tokens_per_call output) before
    # each call; cap that output at the fake's 500 tokens so a $0.005 cap fits a few calls.
    h.services.settings.max_tokens_per_call = 500
    company = h.company()
    # one fake call costs $0.002: plan + a couple of turns exhaust a $0.005 cap
    run_id = company.start("Build a todo CLI", budget_usd=0.005).run_id
    rep = company.approve(run_id)
    assert rep.status == "failed" and rep.failure_reason == "company_budget_exceeded"
    assert rep.cap_usd == 0.005
    assert rep.spent_usd > 0
    assert rep.spent_usd <= rep.cap_usd + 1e-9  # hard cap: never over
    assert _ends_with(h.types(run_id), EventType.RUN_FAILED)


def test_tester_fail_then_retry_then_pass(h: Harness) -> None:
    _happy_scripts(h)
    h.verdicts.extend([False, True])
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    rep = company.approve(run_id)
    assert rep.status == "finished"
    verdicts = h.events(run_id, EventType.TEST_VERDICT)
    assert [e.payload["passed"] for e in verdicts] == [False, True]
    assert h.store.get_run(run_id).tester_attempts == 2
    assert len(h.events(run_id, EventType.RUN_DONE_DECLARED)) == 2
    assert rep.verdict is not None and rep.verdict.attempt == 2


def test_tester_retries_exhausted(h: Harness) -> None:
    _happy_scripts(h)
    h.verdicts.extend([False] * 5)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    rep = company.approve(run_id)
    assert rep.status == "failed" and rep.failure_reason == "tester_retries_exhausted"
    # one attempt plus max_tester_retries retries
    assert len(h.events(run_id, EventType.TEST_VERDICT)) == h.services.settings.limits.max_tester_retries + 1
    assert rep.verdict is not None and not rep.verdict.passed


def test_stall_nudges_then_fails(h: Harness) -> None:
    h.script("ceo", make_ceo(_proposal("builder"), idle=True))
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    rep = company.approve(run_id)
    assert rep.status == "failed" and rep.failure_reason == "stalled"
    nudges = [m for m in h.store.list_memos(run_id) if m.from_id == "system"]
    assert len(nudges) == h.services.settings.max_idle_nudges
    assert all(m.kind == "status" and m.read_at is not None for m in nudges)


def test_superstep_limit_fails_run(h: Harness) -> None:
    h.services.settings.limits.max_supersteps = 2
    _happy_scripts(h)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    rep = company.approve(run_id)
    assert rep.status == "failed" and rep.failure_reason == "max_supersteps_exceeded"


def test_parallel_turns_in_one_superstep(h: Harness) -> None:
    barrier = threading.Barrier(2, timeout=10)
    met: list[str] = []

    def meet() -> None:
        barrier.wait()  # both workers must be inside their turn at the same time
        met.append(threading.current_thread().name)

    h.script("ceo", make_ceo(_proposal("planner", "builder"), delegate_to=("planner", "builder")))
    h.script("planner", make_worker(before=meet))
    h.script("builder", make_worker(before=meet))
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    rep = company.approve(run_id)
    assert rep.status == "finished"
    assert len(met) == 2 and len(set(met)) == 2
    state = company.graph.get_state({"configurable": {"thread_id": run_id}}).values
    assert any(line.startswith("planner: replied") for line in state["turn_log"])
    assert any(line.startswith("builder: replied") for line in state["turn_log"])


def test_agent_exception_is_reported_and_run_continues(h: Harness) -> None:
    h.script("ceo", make_ceo(_proposal("builder")))

    def broken(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
        raise RuntimeError("model exploded")

    h.script("builder", broken)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    rep = company.approve(run_id)
    assert rep.status == "finished"
    ceo = h.store.get_agent_by_name(run_id, "ceo")
    assert ceo is not None
    reports = [m for m in h.store.list_memos(run_id)
               if m.from_id == "system" and m.to_id == ceo.id and "failed" in m.subject]
    assert len(reports) == 1 and "model exploded" in reports[0].body


def test_invalid_proposal_retried_once(h: Harness) -> None:
    h.script("ceo", make_ceo(_proposal("builder"), bad_plans=1))
    h.script("builder", make_worker())
    rep = h.company().start("Build a todo CLI")
    assert rep.awaiting_approval
    assert len(h.events(rep.run_id, EventType.LLM_CALL)) == 2


def test_invalid_proposal_twice_fails_run(h: Harness) -> None:
    h.script("ceo", make_ceo(_proposal("builder"), bad_plans=2))
    rep = h.company().start("Build a todo CLI")
    assert rep.status == "failed" and rep.failure_reason == "invalid_proposal"
    assert not rep.awaiting_approval
    assert not h.events(rep.run_id, EventType.HUMAN_INTERRUPT)


def test_kill_before_planning_halts_without_llm_call(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    _happy_scripts(h)
    original = h.services.workspaces.create

    def create_and_kill(run_id: str) -> Any:
        h.services.killswitch.engage(run_id)
        return original(run_id)

    monkeypatch.setattr(h.services.workspaces, "create", create_and_kill)
    rep = h.company().start("Build a todo CLI")
    assert rep.status == "halted" and rep.failure_reason == "killswitch"
    assert h.llm.calls == []
