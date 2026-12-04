"""Work modes through the API (fake mode): start with a mode, review checkpoints, tasks."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from aicorp.api.app import create_app
from aicorp.api.runner import ThreadRunController
from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL
from aicorp.demo.tasks_script import TASKS_DEMO_GOAL

WAIT_S = 90.0


@pytest.fixture
def api(settings: Settings) -> Iterator[tuple[TestClient, ThreadRunController]]:
    settings.meeting_triggers = []
    ctl = ThreadRunController(settings, fake=True, demo="todo")
    app = create_app(settings, fake=True, demo="todo", controller=ctl, poll_interval_s=0.02)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client, ctl


def _start(client: TestClient, ctl: ThreadRunController, body: dict) -> str:
    r = client.post("/api/runs", json=body)
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    assert ctl.wait_idle(run_id, WAIT_S)
    r = client.post(f"/api/runs/{run_id}/approve", json={"approved": True})
    assert r.status_code == 202, r.text
    assert ctl.wait_idle(run_id, WAIT_S)
    return run_id


def _pending_kind(client: TestClient, run_id: str) -> str | None:
    events = client.get(f"/api/runs/{run_id}/events").json()
    asks = [e for e in events if e["type"] in ("human.interrupt", "human.reply")]
    return asks[-1]["payload"].get("kind") if asks and asks[-1]["type"] == "human.interrupt" \
        else None


def test_versions_run_reviews_then_finishes(api: tuple[TestClient, ThreadRunController]) -> None:
    client, ctl = api
    run_id = _start(client, ctl, {"goal": DEMO_GOAL, "mode": "project", "style": "versions"})
    summary = client.get(f"/api/runs/{run_id}").json()
    assert (summary["mode"], summary["style"], summary["status"]) == (
        "project", "versions", "running")
    assert _pending_kind(client, run_id) == "version_review"
    # The wrong answer for this checkpoint is refused.
    assert client.post(f"/api/runs/{run_id}/review", json={"action": "add", "text": "x"}
                       ).status_code == 409
    r = client.post(f"/api/runs/{run_id}/review",
                    json={"action": "continue", "note": "nice"})
    assert r.status_code == 202 and r.json() == {"run_id": run_id, "action": "review"}
    # A double click while the first answer runs: busy or wrong state, never twice.
    second = client.post(f"/api/runs/{run_id}/review", json={"action": "continue"})
    assert second.status_code == 409
    assert ctl.wait_idle(run_id, WAIT_S)
    assert client.get(f"/api/runs/{run_id}").json()["status"] == "finished"
    starts = [e for e in client.get(f"/api/runs/{run_id}/events").json()
              if e["type"] == "stage.started"]
    assert [e["payload"]["index"] for e in starts] == [0, 1]


def test_tasks_run_board_and_add(api: tuple[TestClient, ThreadRunController]) -> None:
    client, ctl = api
    run_id = _start(client, ctl, {"goal": TASKS_DEMO_GOAL, "mode": "tasks"})
    assert client.get(f"/api/runs/{run_id}").json()["mode"] == "tasks"
    board = client.get(f"/api/runs/{run_id}/tasks").json()
    assert [t["status"] for t in board] == ["passed"] * 3
    assert _pending_kind(client, run_id) == "tasks_review"
    # Adding tasks at the review goes through /tasks too.
    r = client.post(f"/api/runs/{run_id}/tasks", json={"text": "Write a greeting module"})
    assert r.status_code == 202 and r.json()["action"] == "tasks"
    assert ctl.wait_idle(run_id, WAIT_S)
    assert len(client.get(f"/api/runs/{run_id}/tasks").json()) == 4
    r = client.post(f"/api/runs/{run_id}/review", json={"action": "finish"})
    assert r.status_code == 202
    assert ctl.wait_idle(run_id, WAIT_S)
    assert client.get(f"/api/runs/{run_id}").json()["status"] == "finished"


def test_tasks_endpoint_refuses_project_runs(api: tuple[TestClient, ThreadRunController]) -> None:
    client, ctl = api
    run_id = _start(client, ctl, {"goal": DEMO_GOAL})
    assert client.post(f"/api/runs/{run_id}/tasks", json={"text": "more"}).status_code == 409
    assert client.post(f"/api/runs/{run_id}/review", json={"action": "stop"}).status_code == 409
    assert client.get(f"/api/runs/{run_id}").json()["mode"] == "project"


def test_bad_mode_is_422(api: tuple[TestClient, ThreadRunController]) -> None:
    client, _ = api
    assert client.post("/api/runs", json={"goal": "g", "mode": "chaos"}).status_code == 422
