"""Cloud stack Task 2: cloud server mode (api/queue_runner.py).

In cloud mode the API never runs a graph: run actions become jobs on the durable queue and
worker processes run them. The Claude plan and ChatGPT plan logins are refused there, and
a real cloud run needs an Anthropic API key. The tests use SQLite for the queue (the
QueueRunController is passed in); create_app's own start-up check demands Postgres.
"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from aicorp.api.app import create_app
from aicorp.api.queue_runner import (
    KEY_MESSAGE,
    PLAN_MESSAGE,
    CloudConfigError,
    QueueRunController,
    check_cloud_settings,
)
from aicorp.config import Settings
from aicorp.runtime.queue import open_queue

TOKEN = "t0ken-for-tests-0123456789abcdef"


def _settings(tmp_path, **kw) -> Settings:
    s = Settings(home=tmp_path / "home", **kw)
    s.meeting_triggers = []
    s.ensure_dirs()
    return s


def _client(settings: Settings, *, fake: bool = True) -> tuple[TestClient, QueueRunController]:
    ctl = QueueRunController(settings, fake=fake, start_wait_s=0.0)
    app = create_app(settings, fake=fake, controller=ctl)
    return TestClient(app, base_url="http://127.0.0.1"), ctl


def _jobs(settings: Settings, run_id: str):
    queue = open_queue(settings)
    try:
        return queue.list(run_id=run_id)
    finally:
        queue.close()  # type: ignore[attr-defined]


def test_cloud_start_submits_job_not_thread(tmp_path):
    settings = _settings(tmp_path, mode="cloud")
    client, ctl = _client(settings)
    before = {t.name for t in threading.enumerate()}
    r = client.post("/api/runs", json={"goal": "a todo app"})
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    jobs = _jobs(settings, run_id)
    assert [(j.kind, j.status) for j in jobs] == [("start", "queued")]
    assert jobs[0].args["goal"] == "a todo app"
    started = {t.name for t in threading.enumerate()} - before
    assert not any(n.startswith("aicorp-start") for n in started)
    assert ctl.busy(run_id)

    # A worker runs it; the API then queues the approval for a worker too.
    from aicorp.runtime.worker_cli import Worker

    Worker(settings, worker_id="w1", fake=True).run(once=True, poll_s=0.05)
    assert ctl.summary(run_id).status == "awaiting_approval"
    assert not ctl.busy(run_id)
    r = client.post(f"/api/runs/{run_id}/approve", json={"approved": True})
    assert r.status_code == 202, r.text
    assert [j.kind for j in _jobs(settings, run_id)] == ["start", "approve"]
    Worker(settings, worker_id="w1", fake=True).run(once=True, poll_s=0.05)
    assert ctl.summary(run_id).status == "finished"


@pytest.mark.parametrize("model", ["claude-plan:claude-opus-5-5", "chatgpt:gpt-5"])
def test_cloud_refuses_plan_models(tmp_path, monkeypatch, model):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    settings = _settings(tmp_path, mode="cloud")
    settings.role_models["builder"] = model
    client, _ = _client(settings, fake=False)
    r = client.post("/api/runs", json={"goal": "x"})
    assert r.status_code == 400
    assert r.json()["detail"] == PLAN_MESSAGE
    assert PLAN_MESSAGE == ("the Claude plan and ChatGPT plan logins work only in the desktop "
                            "app; cloud runs need an API key model")


def test_cloud_needs_an_api_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    settings = _settings(tmp_path, mode="cloud")
    client, _ = _client(settings, fake=False)
    r = client.post("/api/runs", json={"goal": "x"})
    assert r.status_code == 400
    assert r.json()["detail"] == KEY_MESSAGE
    assert KEY_MESSAGE == "cloud runs need an Anthropic API key: set ANTHROPIC_API_KEY in .env"


def test_cloud_requires_postgres_and_token(tmp_path):
    with pytest.raises(CloudConfigError, match="AICORP_DATABASE_URL"):
        check_cloud_settings(_settings(tmp_path, mode="cloud", api_token=TOKEN))
    with pytest.raises(CloudConfigError, match="AICORP_API_TOKEN"):
        check_cloud_settings(_settings(tmp_path, mode="cloud",
                                       database_url="postgresql://u:p@db/aicorp"))
    check_cloud_settings(_settings(tmp_path, mode="cloud", api_token=TOKEN,
                                   database_url="postgresql://u:p@db/aicorp"))
    # create_app refuses to build a cloud server on SQLite.
    with pytest.raises(CloudConfigError):
        create_app(_settings(tmp_path, mode="cloud", api_token=TOKEN))


def test_cloud_serve_prints_one_line(tmp_path, capsys):
    import argparse

    from aicorp.api.server import cli_serve

    code = cli_serve(argparse.Namespace(host="127.0.0.1", port=0, fake=True, demo=None),
                     _settings(tmp_path, mode="cloud"))
    assert code == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "AICORP_DATABASE_URL" in err[0]


def test_start_is_idempotent_per_request_id(tmp_path):
    settings = _settings(tmp_path, mode="cloud")
    client, _ = _client(settings)
    body = {"goal": "a todo app", "request_id": "6f1c2b9e-1d2a-4c55-9a1e-0b7c3d2e4f50"}
    first = client.post("/api/runs", json=body).json()["run_id"]
    # A second API replica (its own controller, same database) gets the same request.
    client2, _ = _client(settings)
    second = client2.post("/api/runs", json=body).json()["run_id"]
    assert first == second
    assert len(_jobs(settings, first)) == 1


def test_cloud_health_reports_mode_and_workers(tmp_path):
    settings = _settings(tmp_path, mode="cloud")
    client, ctl = _client(settings)
    h = client.get("/api/health").json()
    assert h["mode"] == "cloud" and h["workers"] == 0
    queue = open_queue(settings)
    try:
        queue.beat_worker("w1")  # type: ignore[attr-defined]
    finally:
        queue.close()  # type: ignore[attr-defined]
    assert client.get("/api/health").json()["workers"] == 1


def test_desktop_mode_unchanged(tmp_path):
    from aicorp.api.runner import ThreadRunController

    settings = _settings(tmp_path)
    assert settings.mode == "desktop"
    app = create_app(settings, fake=True)
    assert isinstance(app.state.controller, ThreadRunController)
    assert not isinstance(app.state.controller, QueueRunController)
    h = TestClient(app, base_url="http://127.0.0.1").get("/api/health").json()
    assert h["mode"] == "desktop"


def test_mode_from_env(monkeypatch):
    monkeypatch.setenv("AICORP_MODE", "cloud")
    assert Settings.from_env().mode == "cloud"
