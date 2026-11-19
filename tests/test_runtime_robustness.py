"""Runtime robustness (V1 fix phase, F3): crashes end runs as failed, gate before inbox,
idle-nudge reset, tester retry semantics, kill while waiting, double approval, redaction.

Reuses the fake harness from tests/test_runtime.py.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

import pytest
from langchain_core.messages import AIMessage, BaseMessage
from langgraph.types import Send

from aicorp.errors import AicorpError, TurnAborted
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec
from aicorp.redact import MASK
from aicorp.roles import ceo as ceo_role
from aicorp.runtime.agent_turn import run_agent_turn
from aicorp.runtime.dispatcher import dispatch
from tests.test_runtime import (  # noqa: F401 - `h` is a fixture
    Harness,
    _happy_scripts,
    _proposal,
    fake_team_agent_specs,
    h,
    make_ceo,
    make_worker,
)


class ProviderAuthError(Exception):
    """Stands in for a provider 401."""


def _ceo(h: Harness, run_id: str) -> AgentSpec:
    ceo = h.store.get_agent_by_name(run_id, "ceo")
    assert ceo is not None
    return ceo


# ---- H5: unexpected exceptions end the run as failed ------------------------------------


def test_provider_error_during_ceo_plan_fails_run(h: Harness) -> None:
    def unauthorized(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
        raise ProviderAuthError("401 invalid x-api-key")

    h.script("ceo", unauthorized)
    rep = h.company().start("Build a todo CLI")
    assert rep.status == "failed"
    assert rep.failure_reason == "runtime_error:ProviderAuthError"
    assert not rep.awaiting_approval
    assert [t for t in h.types(rep.run_id) if t != EventType.ALERT_RAISED][-1] == EventType.RUN_FAILED


def test_exception_escaping_a_node_fails_run(h: Harness, monkeypatch: pytest.MonkeyPatch,
                                             caplog: pytest.LogCaptureFixture) -> None:
    _happy_scripts(h)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id

    def boom(run_id: str) -> list[str]:
        raise KeyError("db went away")

    monkeypatch.setattr(h.store, "agents_with_unread", boom)  # dispatcher has no try/except
    with caplog.at_level(logging.ERROR):
        rep = company.approve(run_id)
    assert rep.status == "failed" and rep.failure_reason == "runtime_error:KeyError"
    failed = h.events(run_id, EventType.RUN_FAILED)
    assert [e.payload for e in failed] == [{"status": "failed", "reason": "runtime_error:KeyError"}]
    rec = next(r for r in caplog.records if "graph crashed" in r.getMessage())
    assert rec.exc_info is not None and getattr(rec, "run_id", None) == run_id


def test_apply_org_error_fails_run(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    _happy_scripts(h)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id

    def broken(*a: Any, **k: Any) -> list[AgentSpec]:
        raise ValueError("bad role")

    monkeypatch.setattr(ceo_role, "team_agent_specs", broken)
    rep = company.approve(run_id)
    assert rep.status == "failed" and rep.failure_reason == "runtime_error:ValueError"
    assert [t for t in h.types(run_id) if t != EventType.ALERT_RAISED][-1] == EventType.RUN_FAILED


# ---- M6: gate before the inbox is marked read --------------------------------------------


def test_aborted_turn_leaves_inbox_unread(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    _happy_scripts(h)
    run_id = h.company().start("Build a todo CLI").run_id
    ceo = _ceo(h, run_id)
    memo = h.store.send_memo(Memo(run_id=run_id, kind="task", from_id="owner", to_id=ceo.id,
                                  subject="s", body="b"))

    def abort(spec: AgentSpec) -> None:
        raise TurnAborted("agent_budget_exceeded")

    monkeypatch.setattr(h.services.gate, "check", abort)
    calls = len(h.llm.calls)
    line = run_agent_turn(h.services, run_id, ceo.id)
    assert "aborted (agent_budget_exceeded)" in line
    assert [m.id for m in h.store.unread_memos(ceo.id)] == [memo.id]
    assert not h.events(run_id, EventType.MEMO_READ)
    assert len(h.llm.calls) == calls


def test_dispatcher_skips_agents_the_gate_would_abort(h: Harness,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    _happy_scripts(h)
    run_id = h.company().start("Build a todo CLI").run_id
    ceo = _ceo(h, run_id)
    builder = fake_team_agent_specs(run_id, ceo_role_proposal(), ceo, h.services.settings)[0]
    h.store.add_agent(builder, actor_id="system")
    for to in (ceo.id, builder.id):
        h.store.send_memo(Memo(run_id=run_id, kind="task", from_id="owner", to_id=to,
                               subject="s", body="b"))

    def gate(spec: AgentSpec) -> None:
        if spec.id == builder.id:
            raise TurnAborted("agent_budget_exceeded")

    monkeypatch.setattr(h.services.gate, "check", gate)
    cmd = dispatch(h.services, {"run_id": run_id, "superstep": 0, "idle_nudges": 0})
    assert [s.arg["agent_id"] for s in cmd.goto if isinstance(s, Send)] == [ceo.id]


def ceo_role_proposal() -> Any:
    from aicorp.models.org import OrgProposal

    return OrgProposal(**_proposal("builder"))


# ---- L1: idle nudges reset ------------------------------------------------------------------


def test_idle_nudges_reset_when_someone_has_work(h: Harness) -> None:
    _happy_scripts(h)
    run_id = h.company().start("Build a todo CLI").run_id
    ceo = _ceo(h, run_id)
    h.store.send_memo(Memo(run_id=run_id, kind="status", from_id="owner", to_id=ceo.id,
                           subject="s", body="b"))
    cmd = dispatch(h.services, {"run_id": run_id, "superstep": 3, "idle_nudges": 2})
    assert cmd.update["idle_nudges"] == 0
    assert not [m for m in h.store.list_memos(run_id) if m.from_id == "system"]


def test_idle_nudge_counts_when_nobody_has_work(h: Harness) -> None:
    _happy_scripts(h)
    run_id = h.company().start("Build a todo CLI").run_id
    cmd = dispatch(h.services, {"run_id": run_id, "superstep": 3, "idle_nudges": 1})
    assert cmd.update["idle_nudges"] == 2


# ---- L2: tester retries = 1 attempt + max_tester_retries retries ----------------------------


def test_tester_passes_on_last_allowed_retry(h: Harness) -> None:
    _happy_scripts(h)
    retries = h.services.settings.limits.max_tester_retries
    h.verdicts.extend([False] * retries + [True])
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    rep = company.approve(run_id)
    assert rep.status == "finished"
    assert len(h.events(run_id, EventType.TEST_VERDICT)) == retries + 1


# ---- L3: kill while waiting for approval --------------------------------------------------


@pytest.mark.parametrize("approved", [True, False])
def test_kill_while_waiting_creates_no_agents(h: Harness, approved: bool) -> None:
    _happy_scripts(h)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    h.services.killswitch.engage(run_id, reason="changed mind")
    rep = company.approve(run_id, approved=approved)
    assert rep.status == "halted" and rep.failure_reason == "killswitch"
    assert {a.name for a in h.store.list_agents(run_id)} == {"ceo"}
    assert not h.events(run_id, EventType.ORG_APPROVED)
    assert not h.events(run_id, EventType.ORG_REJECTED)
    assert [t for t in h.types(run_id) if t != EventType.ALERT_RAISED][-1] == EventType.RUN_FAILED


# ---- L4: double approval ----------------------------------------------------------------


def test_approve_rechecks_status_before_resuming(h: Harness) -> None:
    _happy_scripts(h)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    # Another approver got there first: the status moved on, the checkpoint still waits.
    h.store.set_run_status(run_id, "running", actor_id="owner")
    with pytest.raises(AicorpError):
        company.approve(run_id)
    assert not h.events(run_id, EventType.HUMAN_REPLY)


def test_apply_org_resumed_twice_does_not_rehire(h: Harness) -> None:
    _happy_scripts(h)
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    ceo = _ceo(h, run_id)
    # Simulate the first resume having already applied the org.
    for spec in fake_team_agent_specs(run_id, ceo_role_proposal(), ceo, h.services.settings):
        h.store.add_agent(spec, actor_id=ceo.id)
    hired_before = len(h.events(run_id, EventType.AGENT_HIRED))
    company.approve(run_id)
    assert len(h.events(run_id, EventType.AGENT_HIRED)) == hired_before
    assert not h.events(run_id, EventType.ORG_APPROVED)


# ---- L6: failure memos are redacted ---------------------------------------------------------


def test_failure_memo_redacts_secrets(h: Harness) -> None:
    secret = "sk-" + "a1B2c3D4e5F6g7H8i9J0k1L2"
    h.script("ceo", make_ceo(_proposal("builder")))

    def leaky(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
        raise RuntimeError(f"auth failed for key {secret}")

    h.script("builder", leaky)
    h.script("planner", make_worker())
    company = h.company()
    run_id = company.start("Build a todo CLI").run_id
    company.approve(run_id)
    reports = [m for m in h.store.list_memos(run_id)
               if m.from_id == "system" and "failed" in m.subject]
    assert reports and all(secret not in m.body and MASK in m.body for m in reports)
