"""V2 S2 HR: deterministic HR policies (freeze, idle, retire) and the payroll report."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from aicorp.config import FAKE_MODEL, Settings
from aicorp.errors import ToolDenied
from aicorp.governance.policies import apply_hr_policies
from aicorp.models.budget import LedgerEntry
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import OWNER, AgentSpec
from aicorp.models.run import Run
from aicorp.roles.hr import hr_agent_spec, maybe_payroll_report, payroll_numbers
from aicorp.services import Services
from aicorp.tools.base import ROLE_TOOLS
from tests.fakes import FakeLLM, FlatLedger, InMemoryStore, MemKillSwitch, PassGate, text


@dataclass
class FakeHiring:
    """Records retire calls and retires via the store (S1's real policy merges later)."""

    store: InMemoryStore
    calls: list[tuple[str, str, str]] = field(default_factory=list)

    def check(self, caller: AgentSpec, req: Any) -> None:  # pragma: no cover - unused
        raise NotImplementedError

    def hire(self, caller: AgentSpec, req: Any) -> AgentSpec:  # pragma: no cover - unused
        raise NotImplementedError

    def retire(self, agent_id: str, *, actor_id: str, reason: str) -> AgentSpec:
        a = self.store.get_agent(agent_id)
        if a.protected or a.role == "ceo":
            raise ToolDenied("protected")
        self.calls.append((agent_id, actor_id, reason))
        return self.store.set_agent_status(agent_id, "retired", actor_id=actor_id, reason=reason)


@dataclass
class H:
    services: Services
    store: InMemoryStore
    llm: FakeLLM
    hiring: FakeHiring
    run_id: str
    agents: dict[str, AgentSpec]

    def a(self, name: str) -> AgentSpec:
        return self.store.get_agent(self.agents[name].id)

    def hired(self, name: str) -> None:
        """Mark a seat as hired during the run (depth 2): only those are retired (V2 fix)."""
        aid = self.agents[name].id
        self.store.agents[aid] = self.store.agents[aid].model_copy(update={"depth": 2})

    def spend(self, name: str, usd: float) -> None:
        self.store.add_ledger_entry(LedgerEntry(
            run_id=self.run_id, agent_id=self.agents[name].id, model=FAKE_MODEL,
            tokens_in=0, tokens_out=0, usd=usd))

    def memo(self, to: str) -> Memo:
        return self.store.send_memo(Memo(run_id=self.run_id, kind="task", from_id=OWNER,
                                         to_id=self.agents[to].id, subject="s", body="b"))

    def read_all(self, name: str) -> None:
        for m in self.store.unread_memos(self.agents[name].id):
            self.store.mark_read(m.id, reader_id=self.agents[name].id)

    def events(self, t: EventType) -> list[Any]:
        return self.store.events.query(self.run_id, types=[t])

    def step(self, superstep: int, *active: str) -> list[str]:
        """Simulate one superstep: the named agents take a turn, then HR runs."""
        self.store.set_run_superstep(self.run_id, superstep)
        for name in active:
            self.store.touch_agent(self.agents[name].id, superstep)
        return apply_hr_policies(self.services, self.run_id, superstep)


def _spec(run_id: str, name: str, role: str, team: str, budget: float, *,
          parent: AgentSpec | None = None, protected: bool = False) -> AgentSpec:
    return AgentSpec(
        run_id=run_id, name=name, role=role, team=team,
        parent_id=parent.id if parent else None,
        reports_to=parent.id if parent else OWNER, system_prompt=f"You are {name}.",
        tools=[], model=FAKE_MODEL, budget_usd=budget, depth=parent.depth + 1 if parent else 0,
        protected=protected)


@pytest.fixture
def h(settings: Settings) -> H:
    store = InMemoryStore()
    ledger = FlatLedger(store, settings)
    llm = FakeLLM()
    hiring = FakeHiring(store)
    services = Services(settings=settings, store=store, ledger=ledger,  # type: ignore[arg-type]
                        gate=PassGate(store, ledger), killswitch=MemKillSwitch(store),
                        llm=llm, tools=None, workspaces=None,  # type: ignore[arg-type]
                        hiring=hiring)
    run = store.create_run(Run(goal="g", company_budget_usd=1.0, status="running"))
    ceo = store.add_agent(_spec(run.id, "ceo", "ceo", "leadership", 0.15), actor_id="system")
    agents = {"ceo": ceo}
    for name, team, budget in (("planner", "engineering", 0.15),
                               ("builder", "engineering", 0.30)):
        agents[name] = store.add_agent(_spec(run.id, name, name, team, budget, parent=ceo),
                                       actor_id=ceo.id)
    agents["writer"] = store.add_agent(_spec(run.id, "writer", "writer", "content", 0.1,
                                             parent=ceo), actor_id=ceo.id)
    agents["tester"] = store.add_agent(_spec(run.id, "tester", "tester", "independent", 0.1,
                                             protected=True), actor_id="system")
    agents["hr"] = store.add_agent(hr_agent_spec(run.id, settings), actor_id="system")
    return H(services, store, llm, hiring, run.id, agents)


# ---- hr_agent_spec ---------------------------------------------------------------------

def test_hr_agent_spec(settings: Settings) -> None:
    spec = hr_agent_spec("r1", settings)
    assert (spec.role, spec.name, spec.team) == ("hr", "hr", "hr")
    assert spec.protected and spec.parent_id is None and spec.reports_to == OWNER
    assert spec.depth == 0 and spec.tools == ROLE_TOOLS["hr"] == []
    assert spec.model == settings.model_for_role("hr")
    assert spec.budget_usd == pytest.approx(0.05 * settings.limits.company_budget_usd)
    assert "HR" in spec.system_prompt


# ---- freeze hysteresis -----------------------------------------------------------------

def test_freeze_hysteresis(h: H, monkeypatch: pytest.MonkeyPatch) -> None:
    spent = {"usd": 0.0}  # company spend as the ledger reports it (cap is $1.00)
    monkeypatch.setattr(h.services.ledger, "company_spent", lambda run_id: spent["usd"])

    def frozen_at(usd: float, superstep: int) -> bool:
        spent["usd"] = usd
        h.step(superstep)
        return h.store.get_run(h.run_id).hiring_frozen

    assert not frozen_at(0.79, 1)
    assert h.events(EventType.FREEZE_ON) == []
    assert frozen_at(0.80, 2)
    on = h.events(EventType.FREEZE_ON)
    assert len(on) == 1 and on[0].actor_id == h.agents["hr"].id
    assert "80%" in on[0].payload["reason"]
    assert frozen_at(0.75, 3)  # inside the band: stays frozen, no new event
    assert len(h.events(EventType.FREEZE_ON)) == 1 and h.events(EventType.FREEZE_OFF) == []
    assert not frozen_at(0.69, 4)
    assert len(h.events(EventType.FREEZE_OFF)) == 1
    assert not frozen_at(0.75, 5)  # inside the band from below: stays unfrozen
    assert len(h.events(EventType.FREEZE_OFF)) == 1 and len(h.events(EventType.FREEZE_ON)) == 1


# ---- idle / retire ---------------------------------------------------------------------

def test_protected_and_ceo_never_idled_or_retired(h: H) -> None:
    for s in range(1, 20):
        h.step(s)
    for name in ("ceo", "tester", "hr"):
        assert h.a(name).status == "active"
    touched = {e.target_id for t in (EventType.AGENT_IDLE, EventType.AGENT_RETIRED)
               for e in h.events(t)}
    assert not touched & {h.agents[n].id for n in ("ceo", "tester", "hr")}
    assert all(c[0] not in {h.agents[n].id for n in ("ceo", "tester", "hr")}
               for c in h.hiring.calls)


def test_idle_then_retire_timeline(h: H) -> None:
    # N = 3 idle_after, M = 3 retire_after (defaults). The planner works at 1 and 2.
    h.hired("planner")
    h.step(1, "planner", "builder", "writer")
    h.step(2, "planner", "builder", "writer")
    h.memo("builder")  # the builder has mail: never idle while it is unread
    for s in (3, 4):
        h.step(s, "writer")
        assert h.a("planner").status == "active"
    h.step(5, "writer")  # 2 <= 5 - 3: idle now
    assert h.a("planner").status == "idle"
    assert h.a("builder").status == "active"
    idle = [e for e in h.events(EventType.AGENT_IDLE) if e.target_id == h.agents["planner"].id]
    assert len(idle) == 1 and "idle at superstep 5" in idle[0].payload["reason"]
    assert idle[0].actor_id == h.agents["hr"].id

    for s in (6, 7):
        h.step(s, "writer")
        assert h.a("planner").status == "idle"
    assert h.hiring.calls == []
    log = h.step(8, "writer")  # idle since 5, 3 more supersteps
    assert h.a("planner").status == "retired"
    assert h.hiring.calls == [(h.agents["planner"].id, h.agents["hr"].id, "idle")]
    assert any(line.startswith("retired: planner") for line in log)
    assert len(h.events(EventType.AGENT_RETIRED)) == 1
    h.step(9, "writer")
    assert len(h.hiring.calls) == 1  # retired agents are left alone
    # The builder's unread memo kept it active the whole time.
    assert h.a("builder").status == "active"


def test_idle_clock_starts_when_idle_not_when_last_active(h: H) -> None:
    # The writer never runs but has mail until superstep 6, so it can only go idle at 6;
    # it must then get a full M supersteps before retirement.
    h.hired("writer")
    h.memo("writer")
    for s in range(1, 6):
        h.step(s)
    assert h.a("writer").status == "active"
    h.read_all("writer")
    h.step(6)
    assert h.a("writer").status == "idle"
    h.step(8)
    assert h.a("writer").status == "idle"
    h.step(9)
    assert h.a("writer").status == "retired"


def test_reactivation_on_new_memo(h: H) -> None:
    h.hired("planner")
    for s in range(1, 4):
        h.step(s)
    assert h.a("planner").status == "idle"
    h.step(4)
    events_before = len(h.store.events.query(h.run_id))
    h.memo("planner")
    log = h.step(5)
    assert h.a("planner").status == "active"
    assert "active: planner (new memo)" in log
    # memo.sent, then the reactivation itself (V2 fix: agent.reactivated).
    new = h.store.events.query(h.run_id, after_seq=events_before)
    assert [e.type for e in new if e.target_id == h.agents["planner"].id] == [
        EventType.MEMO_SENT, EventType.AGENT_REACTIVATED]
    # It takes its turn, then the clock restarts from that turn.
    h.read_all("planner")
    h.step(6, "planner")
    for s in (7, 8):
        h.step(s)
        assert h.a("planner").status == "active"
    h.step(9)
    assert h.a("planner").status == "idle"
    h.step(11)
    assert h.a("planner").status == "idle"  # idle at 9: no retirement before 12
    h.step(12)
    assert h.a("planner").status == "retired"


def test_retire_without_hiring_policy_does_not_raise(h: H) -> None:
    h.services.hiring = None
    for s in range(1, 10):
        h.step(s)
    assert h.a("planner").status == "idle"


# ---- payroll ---------------------------------------------------------------------------

def test_payroll_numbers_per_team(h: H) -> None:
    h.spend("planner", 0.10)
    h.spend("builder", 0.25)
    h.spend("writer", 0.05)
    h.spend("ceo", 0.02)
    h.store.set_agent_status(h.agents["writer"].id, "idle", actor_id="system", reason="t")
    n = payroll_numbers(h.services, h.run_id)
    teams: Any = n["teams"]
    assert teams["engineering"] == {"spent_usd": pytest.approx(0.35),
                                    "budget_usd": pytest.approx(0.45), "agents": 2}
    assert teams["content"]["spent_usd"] == pytest.approx(0.05)
    assert teams["leadership"]["budget_usd"] == pytest.approx(0.15)
    assert set(teams) == {"leadership", "engineering", "content", "independent", "hr"}
    company: Any = n["company"]
    assert company["spent_usd"] == pytest.approx(0.42) and company["cap_usd"] == 1.0
    assert company["fraction"] == pytest.approx(0.42)
    assert [t["name"] for t in n["top_spenders"]] == ["builder", "planner", "writer"]  # type: ignore[attr-defined]
    assert n["idle"] == ["writer"] and n["retired"] == []
    assert n["hiring_frozen"] is False
    agents: Any = n["agents"]
    assert {a["name"] for a in agents} == set(h.agents)
    assert next(a for a in agents if a["name"] == "builder")["budget_usd"] == 0.30


def test_payroll_report_on_cadence(h: H) -> None:
    h.llm.add("hr", text("Engineering spent the most."), text("Report two."))
    for s in range(1, 5):
        assert maybe_payroll_report(h.services, h.run_id, s) is None
    assert h.events(EventType.HR_REPORT) == []
    assert maybe_payroll_report(h.services, h.run_id, 5) == "Engineering spent the most."
    reports = h.events(EventType.HR_REPORT)
    assert len(reports) == 1
    r = reports[0]
    assert r.actor_id == h.agents["hr"].id
    assert r.payload["text"] == "Engineering spent the most."
    assert r.payload["superstep"] == 5 and r.payload["final"] is False
    assert "teams" in r.payload["numbers"]
    # It was one governed call as HR with no tools, charged to HR.
    assert [(name, tools) for name, _, tools in h.llm.calls] == [("hr", [])]
    assert h.store.agent_spent(h.agents["hr"].id) > 0
    assert maybe_payroll_report(h.services, h.run_id, 6) is None
    assert maybe_payroll_report(h.services, h.run_id, 10) == "Report two."


def test_final_report_once(h: H) -> None:
    h.llm.add("hr", text("Final."))
    assert maybe_payroll_report(h.services, h.run_id, 7, final=True) == "Final."
    assert maybe_payroll_report(h.services, h.run_id, 7, final=True) is None
    reports = h.events(EventType.HR_REPORT)
    assert len(reports) == 1 and reports[0].payload["final"] is True


def test_report_without_text_when_hr_out_of_budget(h: H) -> None:
    hr = h.agents["hr"]
    h.spend("hr", hr.budget_usd)  # HR has spent its whole allocation
    text_out = maybe_payroll_report(h.services, h.run_id, 5)
    assert text_out == ""
    reports = h.events(EventType.HR_REPORT)
    assert len(reports) == 1
    assert reports[0].payload["text"] == "" and reports[0].payload["numbers"]["teams"]
    assert h.llm.calls == []


def test_no_report_without_hr_agent(h: H) -> None:
    h.store.agents.pop(h.agents["hr"].id)
    assert maybe_payroll_report(h.services, h.run_id, 5) is None
    assert h.events(EventType.HR_REPORT) == []
