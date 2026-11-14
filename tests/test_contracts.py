"""Phase 0 smoke tests: contracts import, fakes behave like the Store contract."""

from aicorp.config import FAKE_MODEL, Settings
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run
from aicorp.runtime.fake_llm import FakeLLM, text, tool_call
from aicorp.tools.base import ROLE_TOOLS, TOOL_NAMES
from tests.fakes import FlatLedger, InMemoryStore, MemKillSwitch, PassGate


def _agent(run_id: str, name: str = "builder") -> AgentSpec:
    return AgentSpec(run_id=run_id, name=name, role=name, team="eng", parent_id=None,
                     reports_to="owner", system_prompt="x", tools=["send_memo"],
                     model=FAKE_MODEL, budget_usd=0.01, depth=1)


def test_role_tools_are_known() -> None:
    for tools in ROLE_TOOLS.values():
        assert set(tools) <= set(TOOL_NAMES)
    assert "write_file" not in ROLE_TOOLS["tester"]
    assert "send_memo" not in ROLE_TOOLS["tester"]


def test_fake_llm_scripts_by_name_then_role(settings: Settings) -> None:
    llm = FakeLLM({"builder": [tool_call("list_files", {})], "fixer": [text("hi")]})
    a = _agent("r1")
    assert llm.call(a, [], []).message.tool_calls[0]["name"] == "list_files"
    assert llm.call(a, [], []).message.content == "Nothing more to do."


def test_memstore_emits_events_and_gate_halts_on_kill(settings: Settings) -> None:
    store = InMemoryStore()
    run = store.create_run(Run(goal="g", company_budget_usd=1.0))
    a = store.add_agent(_agent(run.id), actor_id="system")
    store.send_memo(Memo(run_id=run.id, kind="task", from_id="owner", to_id=a.id, subject="s", body="b"))
    assert store.agents_with_unread(run.id) == [a.id]
    ledger = FlatLedger(store, settings)
    gate = PassGate(store, ledger)
    gate.check(a)
    MemKillSwitch(store).engage(run.id)
    types = [e.type for e in store.events.query(run.id)]
    assert types == [EventType.RUN_STARTED, EventType.AGENT_HIRED, EventType.MEMO_SENT,
                     EventType.KILLSWITCH_ENGAGED]
    try:
        gate.check(a)
        raise AssertionError("expected Halted")
    except Exception as e:  # noqa: BLE001
        assert type(e).__name__ == "Halted"
