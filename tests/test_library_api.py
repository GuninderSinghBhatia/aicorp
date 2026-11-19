"""V6 S3: /api/templates, /api/handbook and /api/runs/{id}/forecast (read-only)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from aicorp.api.app import create_app
from aicorp.config import Settings
from aicorp.models.events import EventType
from aicorp.models.run import Run


@pytest.fixture
def client(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("AICORP_SANDBOX", "subprocess")
    settings.sandbox = "subprocess"
    app = create_app(settings, fake=True, demo="todo", poll_interval_s=0.02)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c


def test_templates_route(client: TestClient) -> None:
    r = client.get("/api/templates")
    assert r.status_code == 200
    names = {t["name"]: t for t in r.json()}
    assert names["code_company"]["builtin"] is True
    assert names["content_studio"]["domain"] == "content"
    assert all("system_prompt" not in s for t in names.values() for s in t["roles"])


def test_handbook_route(client: TestClient) -> None:
    assert client.get("/api/handbook").json() == []
    store = client.app.state.store
    for i in (1, 2):
        store.events.emit(f"r{i}", EventType.HANDBOOK_ENTRY, "hr", payload={
            "lesson": f"Lesson {i}.", "template": "code_company", "goal": "g",
            "status": "finished", "tags": ["todo"]})
    data = client.get("/api/handbook").json()
    assert [d["lesson"] for d in data] == ["Lesson 2.", "Lesson 1."]
    assert set(data[0]) == {"run_id", "lesson", "template", "goal", "status", "tags", "ts"}


def test_forecast_route(client: TestClient) -> None:
    assert client.get("/api/runs/nope/forecast").status_code == 404
    store = client.app.state.store
    run = store.create_run(Run(goal="g", company_budget_usd=1.0))
    r = client.get(f"/api/runs/{run.id}/forecast")
    assert r.status_code == 404 and "no forecast" in r.json()["detail"]
    store.events.emit(run.id, EventType.ORG_FORECAST, "system", payload={"total_usd": 0.1})
    store.events.emit(run.id, EventType.ORG_FORECAST, "system", payload={"total_usd": 0.2})
    r = client.get(f"/api/runs/{run.id}/forecast")
    assert r.status_code == 200 and r.json() == {"total_usd": 0.2}
