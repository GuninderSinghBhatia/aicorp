"""The owner talks to the CEO mid-run: POST /api/runs/{id}/message puts a memo from the owner
in the CEO's inbox; the dispatcher gives the CEO a turn to read it."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from aicorp.api.app import create_app
from aicorp.api.runner import ThreadRunController
from aicorp.config import FAKE_MODEL, Settings
from aicorp.models.org import OWNER, AgentSpec
from aicorp.models.run import Run


@pytest.fixture
def world(settings: Settings) -> Iterator[tuple[TestClient, Any]]:
    ctl = ThreadRunController(settings, fake=True)
    app = create_app(settings, fake=True, controller=ctl, poll_interval_s=0.02)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client, ctl.services.store


def _run(store: Any, status: str = "running", *, ceo: bool = True) -> tuple[str, str | None]:
    run = store.create_run(Run(goal="build a thing", company_budget_usd=1.0))
    if status != "planning":
        store.set_run_status(run.id, status, actor_id="system")
    ceo_id = None
    if ceo:
        ceo_id = store.add_agent(AgentSpec(
            run_id=run.id, name="ceo", role="ceo", team="leadership", parent_id=None,
            reports_to=OWNER, system_prompt="x", tools=[], model=FAKE_MODEL, budget_usd=0.3,
            depth=0), actor_id="system").id
    return run.id, ceo_id


def test_message_reaches_the_ceo_inbox(world: Any) -> None:
    client, store = world
    run_id, ceo_id = _run(store)
    r = client.post(f"/api/runs/{run_id}/message", json={"text": "  Please add a README too.  "})
    assert r.status_code == 202, r.text
    assert r.json() == {"run_id": run_id, "action": "message"}
    inbox = store.unread_memos(ceo_id)
    assert len(inbox) == 1
    memo = inbox[0]
    assert (memo.from_id, memo.to_id, memo.kind) == (OWNER, ceo_id, "task")
    assert memo.body == "Please add a README too."
    assert "owner" in memo.subject.lower()
    sent = [e for e in store.events.query(run_id) if e.type.value == "memo.sent"]
    assert sent and sent[-1].actor_id == OWNER


@pytest.mark.parametrize("status", ["finished", "failed", "halted", "awaiting_approval", "planning"])
def test_message_needs_a_working_run(world: Any, status: str) -> None:
    client, store = world
    run_id, _ = _run(store, status)
    r = client.post(f"/api/runs/{run_id}/message", json={"text": "hello"})
    assert r.status_code == 409, (status, r.text)


def test_message_without_a_ceo_is_refused(world: Any) -> None:
    client, store = world
    run_id, _ = _run(store, ceo=False)
    assert client.post(f"/api/runs/{run_id}/message", json={"text": "hi"}).status_code == 409


@pytest.mark.parametrize("body", [{"text": ""}, {"text": "   "}, {}, {"text": "x" * 4001}])
def test_message_text_is_validated(world: Any, body: dict[str, Any]) -> None:
    client, store = world
    run_id, ceo_id = _run(store)
    assert client.post(f"/api/runs/{run_id}/message", json=body).status_code == 422
    assert store.unread_memos(ceo_id) == []


def test_message_to_an_unknown_run_is_404(world: Any) -> None:
    client, _ = world
    assert client.post("/api/runs/nope/message", json={"text": "hi"}).status_code == 404
