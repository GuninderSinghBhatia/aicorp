"""S1 Hiring unit tests: HiringManager.check / hire / retire and the hire / request_retire
tools. Part C 2.7, governance.contracts.HiringPolicy."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aicorp.bus.store import SqliteStore
from aicorp.config import FAKE_MODEL, Settings
from aicorp.errors import HireDenied, ToolDenied
from aicorp.governance.hiring import HiringManager
from aicorp.models.budget import LedgerEntry
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec, HireRequest
from aicorp.models.run import Artifact, Run
from aicorp.services import Services
from aicorp.tools.base import ROLE_TOOLS, ToolContext
from aicorp.tools.registry import build_registry
from aicorp.workspace.manager import WorkspaceManager
from tests.fakes import FakeLLM, FlatLedger, InMemoryStore, MemKillSwitch, PassGate

WORKER_TOOLS = ["send_memo", "read_file", "write_file", "list_files", "hire", "request_retire"]


class ReparentStore(InMemoryStore):
    """Kept as a name: InMemoryStore now implements set_agent_parent (with its event)."""


def spec(run_id: str, name: str, *, role: str = "builder", parent: AgentSpec | None = None,
         budget: float = 0.2, can_hire: bool = True, max_children: int = 4,
         tools: list[str] | None = None, protected: bool = False, depth: int | None = None,
         team: str = "engineering") -> AgentSpec:
    return AgentSpec(
        run_id=run_id, name=name, role=role, team=team,
        parent_id=parent.id if parent else None,
        reports_to=parent.id if parent else "owner", system_prompt=f"you are {name}",
        tools=list(WORKER_TOOLS if tools is None else tools), model=FAKE_MODEL,
        budget_usd=budget, can_hire=can_hire, max_children=max_children,
        depth=(parent.depth + 1 if parent else 0) if depth is None else depth,
        protected=protected,
    )


def req(name: str = "intern1", *, budget: float = 0.05, tools: list[str] | None = None,
        **kw: Any) -> HireRequest:
    return HireRequest(name=name, role=kw.pop("role", "intern"), system_prompt="help",
                       tools=["send_memo", "read_file"] if tools is None else tools,
                       budget_usd=budget, task_subject=kw.pop("task_subject", "do X"),
                       task_body=kw.pop("task_body", "please do X"), **kw)


class Co:
    """Run with CEO ($0.5), tester (protected), builder ($0.2) under the CEO."""

    def __init__(self, settings: Settings, store: Any = None) -> None:
        self.settings = settings
        self.store = store if store is not None else ReparentStore()
        self.ledger = FlatLedger(self.store, settings)
        self.hiring = HiringManager(self.store, self.ledger, settings)
        self.services = Services(
            settings=settings, store=self.store, ledger=self.ledger,
            gate=PassGate(self.store, self.ledger), killswitch=MemKillSwitch(self.store),
            llm=FakeLLM(), tools=build_registry(), workspaces=WorkspaceManager(settings),
            hiring=self.hiring,
        )
        self.run = self.store.create_run(Run(goal="g", company_budget_usd=1.0))
        rid = self.run.id
        self.ceo = self.store.add_agent(
            spec(rid, "ceo", role="ceo", budget=0.5, tools=ROLE_TOOLS["ceo"]), actor_id="system")
        self.tester = self.store.add_agent(
            spec(rid, "tester", role="tester", budget=0.1, can_hire=False, max_children=0,
                 tools=ROLE_TOOLS["tester"], protected=True), actor_id="system")
        self.builder = self.store.add_agent(
            spec(rid, "builder", parent=self.ceo, budget=0.2), actor_id="system")

    def get(self, name: str) -> AgentSpec:
        a = self.store.get_agent_by_name(self.run.id, name)
        assert a is not None
        return a

    def spend(self, agent: AgentSpec, usd: float) -> None:
        self.store.add_ledger_entry(LedgerEntry(run_id=self.run.id, agent_id=agent.id,
                                                model=FAKE_MODEL, tokens_in=0, tokens_out=0,
                                                usd=usd))

    def call(self, name: str, tool: str, args: dict[str, Any]):  # noqa: ANN201
        ctx = ToolContext(services=self.services, run_id=self.run.id, agent=self.get(name))
        return self.services.tools.execute(ctx, tool, args)

    def events(self, *types: EventType) -> list[Any]:
        return self.store.events.query(self.run.id, types=list(types) or None)

    def last_seq(self) -> int:
        evs = self.store.events.query(self.run.id)
        return evs[-1].seq if evs else 0


@pytest.fixture
def co(settings: Settings) -> Co:
    return Co(settings)


def denied(co: Co, caller: AgentSpec, r: HireRequest) -> str:
    with pytest.raises(HireDenied) as ei:
        co.hiring.check(caller, r)
    return ei.value.reason


# ---- check: every denial reason ----------------------------------------------------


def test_check_passes_and_emits_nothing(co: Co) -> None:
    before = co.last_seq()
    co.hiring.check(co.builder, req())
    assert co.last_seq() == before


def test_cannot_hire(co: Co) -> None:
    a = co.store.add_agent(spec(co.run.id, "nohire", parent=co.ceo, can_hire=False),
                           actor_id="system")
    assert denied(co, a, req()) == "cannot_hire"


def test_max_children_counts_non_retired(co: Co) -> None:
    a = co.store.add_agent(spec(co.run.id, "mgr", parent=co.ceo, max_children=1, budget=0.2),
                           actor_id="system")
    kid = co.hiring.hire(a, req("k1"))
    assert denied(co, co.get("mgr"), req("k2")) == "max_children"
    co.hiring.retire(kid.id, actor_id="hr", reason="r")
    co.hiring.check(co.get("mgr"), req("k2"))  # retired child frees the seat


def test_max_depth(co: Co, settings: Settings) -> None:
    assert settings.limits.max_depth == 2
    kid = co.hiring.hire(co.builder, req("k1", can_hire=True, max_children=2))
    assert kid.depth == 2
    assert denied(co, kid, req("k2", budget=0.001)) == "max_depth"


def test_max_agents_counts_every_non_retired_agent(settings: Settings) -> None:
    settings.limits = settings.limits.model_copy(update={"max_agents": 4})
    co = Co(settings)  # ceo, tester, builder = 3
    co.hiring.hire(co.builder, req("k1"))
    assert denied(co, co.get("builder"), req("k2")) == "max_agents"
    co.store.set_agent_status(co.get("k1").id, "idle", actor_id="hr")
    assert denied(co, co.get("builder"), req("k2")) == "max_agents"  # idle still counts
    co.hiring.retire(co.get("k1").id, actor_id="hr", reason="r")
    co.hiring.check(co.get("builder"), req("k2"))


def test_hiring_freeze(co: Co) -> None:
    co.store.set_hiring_frozen(co.run.id, True, actor_id="hr", reason="80%")
    assert denied(co, co.builder, req()) == "hiring_freeze"


def test_budget_reserve_boundary(co: Co, settings: Settings) -> None:
    assert settings.hire_reserve_fraction == 0.1
    co.spend(co.builder, 0.1)  # remaining 0.1 -> may hand out at most 0.09
    co.hiring.check(co.builder, req(budget=0.09))
    assert denied(co, co.builder, req(budget=0.0901)) == "budget"


def test_tools_not_subset(co: Co) -> None:
    assert denied(co, co.builder, req(tools=["send_memo", "run_shell"])) == "tools_not_subset"


def test_ceo_only_tool_denied_even_for_ceo(co: Co) -> None:
    assert denied(co, co.ceo, req(tools=["declare_done"])) == "tools_not_subset"


@pytest.mark.parametrize("name", ["builder", "ceo", "tester", "hr", "owner", "system", "HR",
                                  "team:eng"])
def test_name_taken_or_reserved(co: Co, name: str) -> None:
    assert denied(co, co.ceo, req(name)) == "name_taken"


def test_name_of_retired_agent_stays_taken(co: Co) -> None:
    kid = co.hiring.hire(co.builder, req("k1"))
    co.hiring.retire(kid.id, actor_id="hr", reason="r")
    assert denied(co, co.get("builder"), req("k1")) == "name_taken"


def test_check_rereads_caller_from_store(co: Co) -> None:
    stale = co.builder
    co.hiring.hire(stale, req("k1", budget=0.15))  # builder now has 0.05
    assert denied(co, stale, req("k2", budget=0.1)) == "budget"


# ---- hire --------------------------------------------------------------------------


def test_hire_carves_budget_and_inserts_child(co: Co) -> None:
    before = co.last_seq()
    kid = co.hiring.hire(co.builder, req("k1", budget=0.05, team=""))
    builder = co.get("builder")
    assert builder.budget_usd == pytest.approx(0.15)
    assert kid.budget_usd == 0.05
    assert (kid.parent_id, kid.reports_to, kid.depth) == (builder.id, builder.id, 2)
    assert kid.team == "engineering"
    assert kid.model == co.settings.model_for_role("intern")
    assert kid.tools == ["send_memo", "read_file", "update_task"]  # task board goes with memos
    assert kid.status == "active" and not kid.protected
    assert co.store.get_agent(kid.id) == kid
    evs = [e for e in co.store.events.query(co.run.id) if e.seq > before]
    assert [e.type for e in evs] == [EventType.BUDGET_ALLOCATED, EventType.AGENT_HIRED,
                                     EventType.MEMO_SENT]
    alloc, hired, memo = evs
    assert alloc.target_id == builder.id and alloc.payload["old"] == 0.2
    assert alloc.payload["new"] == pytest.approx(0.15)
    assert hired.target_id == kid.id and hired.actor_id == builder.id
    assert memo.actor_id == builder.id and memo.target_id == kid.id
    assert memo.payload["kind"] == "task" and memo.payload["subject"] == "do X"
    assert memo.payload["body"] == "please do X"
    assert [m.subject for m in co.store.unread_memos(kid.id)] == ["do X"]


def test_hire_team_model_and_flags_from_request(co: Co) -> None:
    # V2 fix: a requested model must be the caller's or the role default.
    co.settings.role_models["intern"] = "anthropic:x"
    kid = co.hiring.hire(co.ceo, req("k1", team="research", model="anthropic:x",
                                     can_hire=True, max_children=2))
    assert (kid.team, kid.model, kid.can_hire, kid.max_children, kid.depth) == (
        "research", "anthropic:x", True, 2, 1)


def test_hire_denied_changes_nothing(co: Co) -> None:
    before = co.last_seq()
    with pytest.raises(HireDenied):
        co.hiring.hire(co.builder, req(budget=0.5))
    assert co.last_seq() == before
    assert co.get("builder").budget_usd == 0.2
    assert co.store.get_agent_by_name(co.run.id, "intern1") is None


def test_parallel_hires_cannot_both_pass_a_limit(settings: Settings) -> None:
    import threading

    settings.limits = settings.limits.model_copy(update={"max_agents": 6})
    co = Co(settings)
    results: list[str] = []
    barrier = threading.Barrier(8)

    def worker(i: int) -> None:
        barrier.wait()
        try:
            co.hiring.hire(co.get("builder"), req(f"k{i}", budget=0.01))
            results.append("ok")
        except HireDenied as e:
            results.append(e.reason)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 3  # 3 seed agents + 3 hires = max_agents 6
    assert len([a for a in co.store.list_agents(co.run.id) if a.status != "retired"]) == 6


# ---- retire ------------------------------------------------------------------------


def test_retire_refunds_unspent_budget_to_parent(co: Co) -> None:
    kid = co.hiring.hire(co.builder, req("k1", budget=0.05))
    co.spend(kid, 0.02)
    before = co.last_seq()
    out = co.hiring.retire(kid.id, actor_id="hr", reason="idle")
    assert out.status == "retired"
    assert co.get("builder").budget_usd == pytest.approx(0.15 + 0.03)
    assert co.get("k1").budget_usd == pytest.approx(0.02)  # what it actually spent
    evs = [e for e in co.store.events.query(co.run.id) if e.seq > before]
    assert [e.type for e in evs] == [EventType.MEMO_SENT, EventType.AGENT_RETIRED,
                                     EventType.BUDGET_ALLOCATED, EventType.BUDGET_ALLOCATED,
                                     EventType.TASK_UPDATED]
    assert evs[1].actor_id == "hr" and evs[1].payload["reason"] == "idle"
    assert {e.target_id for e in evs[2:4]} == {kid.id, co.builder.id}
    # task board: the kid's open hire task moves to its manager
    assert evs[4].target_id == co.builder.id
    assert evs[4].payload["owner_id"] == co.builder.id and evs[4].payload["status"] == "todo"


def test_retire_fully_spent_agent_refunds_nothing(co: Co) -> None:
    kid = co.hiring.hire(co.builder, req("k1", budget=0.05))
    co.spend(kid, 0.06)  # overshoot by one call
    before = co.last_seq()
    co.hiring.retire(kid.id, actor_id="hr", reason="r")
    types = [e.type for e in co.store.events.query(co.run.id) if e.seq > before]
    assert EventType.BUDGET_ALLOCATED not in types
    assert co.get("builder").budget_usd == pytest.approx(0.15)


def test_retire_summary_memo_content(co: Co) -> None:
    kid = co.hiring.hire(co.builder, req("k1", budget=0.05))
    rid = co.run.id
    co.store.record_artifact(Artifact(run_id=rid, path="src/app.py", sha256="a", author_id=kid.id))
    co.store.record_artifact(Artifact(run_id=rid, path="other.py", sha256="b",
                                      author_id=co.builder.id))
    q_open = co.store.send_memo(Memo(run_id=rid, kind="question", from_id=co.builder.id,
                                     to_id=kid.id, subject="open q", body="?",
                                     requires_response=True))
    q_done = co.store.send_memo(Memo(run_id=rid, kind="question", from_id=co.builder.id,
                                     to_id=kid.id, subject="answered q", body="?",
                                     requires_response=True))
    co.store.send_memo(Memo(run_id=rid, kind="answer", from_id=kid.id, to_id=co.builder.id,
                            subject="re: answered q", body="!", thread_id=q_done.thread_id))
    co.store.send_memo(Memo(run_id=rid, kind="status", from_id=kid.id, to_id=co.builder.id,
                            subject="progress", body="."))
    co.hiring.retire(kid.id, actor_id="hr", reason="done")

    summary = [m for m in co.store.list_memos(rid)
               if m.to_id == co.builder.id and m.kind == "status" and m.from_id == kid.id
               and m.subject != "progress"]
    assert len(summary) == 1
    m = summary[0]
    assert "k1" in m.subject
    art = co.store.list_artifacts(rid)[0]
    assert "src/app.py" in m.body and art.id in m.body and art.id in m.artifact_refs
    assert "other.py" not in m.body
    assert "open q" in m.body and q_open.thread_id in m.body
    open_section = m.body.split("Open threads")[1].split("Last memos")[0]
    assert "answered q" not in open_section
    last = m.body.split("Last memos")[1]
    assert "re: answered q" in last and "progress" in last and "answered q" in last
    assert "open q" not in last  # only the last 3
    assert "done" in m.body


def test_retire_reparents_children(co: Co) -> None:
    mid = co.hiring.hire(co.ceo, req("mid", budget=0.1, can_hire=True, max_children=2,
                                     tools=["send_memo", "read_file", "hire"]))
    leaf = co.hiring.hire(mid, req("leaf", budget=0.02))
    co.hiring.retire(mid.id, actor_id="hr", reason="r")
    leaf2 = co.store.get_agent(leaf.id)
    assert (leaf2.parent_id, leaf2.reports_to) == (co.ceo.id, co.ceo.id)
    assert leaf2.depth == 2  # the stored column keeps the depth at hire
    assert co.hiring.effective_depth(leaf2) == 1  # it now sits right under the CEO
    moved = [e for e in co.events(EventType.AGENT_REPARENTED) if e.target_id == leaf.id]
    assert [e.payload["new_depth"] for e in moved] == [1]
    assert leaf2.budget_usd == 0.02
    summary = [m for m in co.store.list_memos(co.run.id)
               if m.from_id == mid.id and m.to_id == co.ceo.id]
    assert "leaf" in summary[0].body


@pytest.mark.parametrize("who", ["tester", "ceo"])
def test_retire_refuses_protected_and_ceo(co: Co, who: str) -> None:
    before = co.last_seq()
    with pytest.raises(ToolDenied):
        co.hiring.retire(co.get(who).id, actor_id="hr", reason="r")
    assert co.last_seq() == before
    assert co.get(who).status == "active"


def test_retire_twice_refused(co: Co) -> None:
    kid = co.hiring.hire(co.builder, req("k1"))
    co.hiring.retire(kid.id, actor_id="hr", reason="r")
    with pytest.raises(ToolDenied):
        co.hiring.retire(kid.id, actor_id="hr", reason="r")


def test_retire_summary_sent_before_retirement(co: Co) -> None:
    kid = co.hiring.hire(co.builder, req("k1"))
    co.hiring.retire(kid.id, actor_id="hr", reason="r")
    evs = co.events(EventType.MEMO_SENT, EventType.AGENT_RETIRED)
    sent = next(e for e in evs if e.type == EventType.MEMO_SENT and e.actor_id == kid.id)
    retired = next(e for e in evs if e.type == EventType.AGENT_RETIRED)
    assert sent.seq < retired.seq


# ---- tools -------------------------------------------------------------------------


def hire_args(name: str = "intern1", **kw: Any) -> dict[str, Any]:
    return req(name, **kw).model_dump()


def test_hire_tool_success(co: Co) -> None:
    res = co.call("builder", "hire", hire_args(budget=0.05))
    assert res.ok, res.output
    assert res.output == "hired intern1 (intern, budget $0.05)"
    assert co.get("intern1").parent_id == co.builder.id
    assert co.events(EventType.TOOL_CALL)[-1].payload["tool"] == "hire"


def test_hire_tool_denial_emits_tool_denied(co: Co) -> None:
    co.store.set_hiring_frozen(co.run.id, True, actor_id="hr", reason="x")
    res = co.call("builder", "hire", hire_args())
    assert not res.ok and "hiring_freeze" in res.output
    assert co.events(EventType.TOOL_DENIED)[-1].payload["tool"] == "hire"
    assert co.store.get_agent_by_name(co.run.id, "intern1") is None


def test_request_retire_tool_success(co: Co) -> None:
    co.hiring.hire(co.builder, req("k1", budget=0.05))
    res = co.call("builder", "request_retire", {"agent": "k1", "reason": "finished"})
    assert res.ok, res.output
    assert "k1" in res.output
    retired = co.events(EventType.AGENT_RETIRED)[-1]
    assert retired.actor_id == "hr"
    assert retired.payload["reason"] == "requested by builder: finished"
    assert co.get("k1").status == "retired"


@pytest.mark.parametrize("target", ["nobody", "tester", "builder", "ceo"])
def test_request_retire_only_own_direct_reports(co: Co, target: str) -> None:
    res = co.call("builder", "request_retire", {"agent": target, "reason": "x"})
    assert not res.ok
    assert co.events(EventType.TOOL_DENIED)[-1].payload["tool"] == "request_retire"
    assert co.events(EventType.AGENT_RETIRED) == []


def test_request_retire_not_grandchildren(co: Co) -> None:
    mid = co.hiring.hire(co.ceo, req("mid", budget=0.1, can_hire=True, max_children=1,
                                     tools=["send_memo", "hire"]))
    co.hiring.hire(mid, req("leaf", budget=0.01, tools=["send_memo"]))
    res = co.call("ceo", "request_retire", {"agent": "leaf", "reason": "x"})
    assert not res.ok
    assert co.get("leaf").status == "active"


def test_request_retire_protected_direct_report_refused(co: Co) -> None:
    co.store.add_agent(spec(co.run.id, "guard", parent=co.builder, protected=True,
                            can_hire=False), actor_id="system")
    res = co.call("builder", "request_retire", {"agent": "guard", "reason": "x"})
    assert not res.ok
    assert co.get("guard").status == "active"


def test_request_retire_already_retired_refused(co: Co) -> None:
    kid = co.hiring.hire(co.builder, req("k1"))
    co.hiring.retire(kid.id, actor_id="hr", reason="r")
    res = co.call("builder", "request_retire", {"agent": "k1", "reason": "x"})
    assert not res.ok


def test_declare_done_still_works(co: Co) -> None:
    res = co.call("ceo", "declare_done", {"summary": "all done"})
    assert res.ok
    assert co.store.get_run(co.run.id).done_declared


# ---- real SqliteStore --------------------------------------------------------------


def test_hire_and_retire_on_sqlite_store(settings: Settings, tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "h.sqlite")
    try:
        co = Co(settings, store=store)
        res = co.call("builder", "hire", hire_args("k1", budget=0.05))
        assert res.ok, res.output
        kid = co.get("k1")
        assert kid.depth == 2 and kid.parent_id == co.builder.id
        assert co.get("builder").budget_usd == pytest.approx(0.15)
        co.spend(kid, 0.01)
        res = co.call("builder", "request_retire", {"agent": "k1", "reason": "done"})
        assert res.ok, res.output
        assert co.get("k1").status == "retired"
        assert co.get("builder").budget_usd == pytest.approx(0.19)
        types = [e.type for e in co.events()]
        for t in (EventType.BUDGET_ALLOCATED, EventType.AGENT_HIRED, EventType.MEMO_SENT,
                  EventType.AGENT_RETIRED):
            assert t in types
        with pytest.raises(HireDenied):
            co.hiring.check(co.get("builder"), req("k1"))
    finally:
        store.close()
