"""Desktop app (Task 3): a run cut off when the app closes is reported as `interrupted`, and
POST /api/runs/{id}/resume continues it from its LangGraph checkpoint (the same code path
as `aicorp resume`). Scripted fake company, tmp AICORP home.

The "app close" is simulated in-process like tests/test_resume_crash.py does it across
processes: the builder's 5th LLM call (after every tool effect of its turn) hangs, and a
new controller + app on the same settings stands in for the next launch.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from aicorp.api.app import create_app
from aicorp.api.runner import ThreadRunController
from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL

WAIT_S = 60.0


class _Abandoned(Exception):
    """Raised in the abandoned (pre-restart) thread at teardown so it ends."""


class _HangingLLM:
    def __init__(self, inner: Any, hanging: threading.Event, release: threading.Event) -> None:
        self.inner = inner
        self.scripts = inner.scripts
        self.hanging = hanging
        self.release = release
        self.builder_calls = 0

    def call(self, agent: Any, messages: Any, tools: Any) -> Any:
        if agent.name == "builder":
            self.builder_calls += 1
            if self.builder_calls == 5:
                self.hanging.set()
                self.release.wait()
                raise _Abandoned("the app was closed")
        return self.inner.call(agent, messages, tools)


class _HangingController(ThreadRunController):
    """A controller whose builder stops answering mid-build: the app 'closes' there."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.hanging = threading.Event()
        self.release = threading.Event()

    def _company(self, *, skip_planning: bool, demo: str | None = None,
                 mode: str = "project", style: str = "one_shot") -> Any:
        from aicorp.cli import services_for
        from aicorp.runtime.company import Company

        settings = self.settings.model_copy(deep=True)
        services = services_for(settings, fake=self.fake, skip_planning=skip_planning,
                                demo=demo or self.demo, mode=mode, style=style)
        services.llm = _HangingLLM(services.llm, self.hanging, self.release)
        return Company(services)


def _app(settings: Settings, ctl: ThreadRunController) -> TestClient:
    app = create_app(settings, fake=True, demo="todo", controller=ctl, poll_interval_s=0.02)
    return TestClient(app, base_url="http://127.0.0.1")


@pytest.fixture
def api(settings: Settings) -> Iterator[tuple[TestClient, ThreadRunController]]:
    ctl = ThreadRunController(settings, fake=True, demo="todo")
    with _app(settings, ctl) as client:
        yield client, ctl


@pytest.fixture
def restarted(settings: Settings) -> Iterator[tuple[TestClient, ThreadRunController, str]]:
    """A todo run cut off mid-build, seen by a freshly started controller + app."""
    old = _HangingController(settings, fake=True, demo="todo")
    with _app(settings, old) as client:
        run_id = _start(client, old)
        r = client.post(f"/api/runs/{run_id}/approve", json={"approved": True})
        assert r.status_code == 202, r.text
        assert old.hanging.wait(WAIT_S), "the builder never reached its 5th call"
    time.sleep(0.3)  # let the checkpointer's writes settle, as in a real close
    try:
        ctl = ThreadRunController(settings, fake=True, demo="todo")
        with _app(settings, ctl) as client:
            yield client, ctl, run_id
            assert ctl.wait_idle(run_id, WAIT_S)
    finally:
        old.release.set()
        old.wait_idle(run_id, WAIT_S)


def _start(client: TestClient, ctl: ThreadRunController) -> str:
    r = client.post("/api/runs", json={"goal": DEMO_GOAL})
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    assert ctl.wait_idle(run_id, WAIT_S)
    return run_id


def _summary(client: TestClient, run_id: str) -> dict[str, Any]:
    r = client.get(f"/api/runs/{run_id}")
    assert r.status_code == 200, r.text
    return r.json()


def _resume(client: TestClient, run_id: str) -> Any:
    return client.post(f"/api/runs/{run_id}/resume", json={})


def test_interrupted_after_restart(
        restarted: tuple[TestClient, ThreadRunController, str]) -> None:
    client, _, run_id = restarted
    events = client.get(f"/api/runs/{run_id}/events").json()
    assert any(e["type"] == "llm.call" and e["payload"].get("agent_name") == "builder"
               for e in events)
    s = _summary(client, run_id)
    assert s["status"] == "running"
    assert s["busy"] is False and s["killed"] is False
    assert s["interrupted"] is True
    listed = {r["run_id"]: r for r in client.get("/api/runs").json()}
    assert listed[run_id]["interrupted"] is True


def test_resume_finishes_interrupted_run(
        restarted: tuple[TestClient, ThreadRunController, str]) -> None:
    client, ctl, run_id = restarted
    r = _resume(client, run_id)
    assert r.status_code == 202, r.text
    assert r.json() == {"run_id": run_id, "action": "resume"}
    assert ctl.wait_idle(run_id, WAIT_S)
    s = _summary(client, run_id)
    assert s["status"] == "finished"
    assert s["interrupted"] is False
    types = [e["type"] for e in client.get(f"/api/runs/{run_id}/events").json()]
    assert types.count("run.resumed") == 1
    assert types.count("run.finished") == 1
    assert "test.verdict" in types


def test_waiting_run_is_not_interrupted(
        api: tuple[TestClient, ThreadRunController]) -> None:
    client, ctl = api
    run_id = _start(client, ctl)
    s = _summary(client, run_id)
    assert s["status"] == "awaiting_approval"
    assert s["interrupted"] is False
    # Also after a restart: a new controller still sees it waiting, not interrupted.
    ctl2 = ThreadRunController(ctl.settings, fake=True, demo="todo")
    assert ctl2.summary(run_id).interrupted is False


def test_resume_refuses_wrong_states(
        api: tuple[TestClient, ThreadRunController]) -> None:
    client, ctl = api
    assert _resume(client, "nope").status_code == 404

    run_id = _start(client, ctl)
    assert _resume(client, run_id).status_code == 409  # awaiting approval

    r = client.post(f"/api/runs/{run_id}/approve", json={"approved": True})
    assert r.status_code == 202
    assert _resume(client, run_id).status_code == 409  # busy (approve running)
    assert ctl.wait_idle(run_id, WAIT_S)
    assert _summary(client, run_id)["status"] == "finished"
    assert _resume(client, run_id).status_code == 409  # finished


def test_resume_twice_and_killed_refused(
        restarted: tuple[TestClient, ThreadRunController, str]) -> None:
    client, ctl, run_id = restarted
    r1 = _resume(client, run_id)
    r2 = _resume(client, run_id)
    assert r1.status_code == 202, r1.text
    assert r2.status_code == 409  # the first resume is still running
    assert ctl.wait_idle(run_id, WAIT_S)
    types = [e["type"] for e in client.get(f"/api/runs/{run_id}/events").json()]
    assert types.count("run.resumed") == 1


def test_killed_interrupted_run_is_not_resumed(
        restarted: tuple[TestClient, ThreadRunController, str]) -> None:
    client, _, run_id = restarted
    assert client.post(f"/api/runs/{run_id}/kill", json={"reason": "stop"}).status_code == 200
    s = _summary(client, run_id)
    assert s["killed"] is True and s["interrupted"] is False
    assert _resume(client, run_id).status_code == 409


def _spy_open_folder(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    from aicorp import desktop

    opened: list[Any] = []
    monkeypatch.setattr(desktop, "open_folder", opened.append)
    return opened


def test_open_folder_404_outside_desktop(
        api: tuple[TestClient, ThreadRunController],
        monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctl = api
    monkeypatch.delenv("AICORP_DESKTOP", raising=False)
    opened = _spy_open_folder(monkeypatch)
    run_id = _start(client, ctl)
    assert client.post(f"/api/runs/{run_id}/open-folder", json={}).status_code == 404
    assert opened == []


def test_open_folder_opens_workspace(
        api: tuple[TestClient, ThreadRunController], settings: Settings,
        monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctl = api
    monkeypatch.setenv("AICORP_DESKTOP", "1")
    opened = _spy_open_folder(monkeypatch)
    run_id = _start(client, ctl)
    (settings.workspaces_dir / run_id).mkdir(parents=True, exist_ok=True)
    r = client.post(f"/api/runs/{run_id}/open-folder", json={})
    assert r.status_code == 200, r.text
    assert r.json() == {"opened": True}
    assert opened == [settings.workspaces_dir / run_id]
    assert client.post("/api/runs/nope/open-folder", json={}).status_code == 404


def test_open_folder_409_before_workspace_exists(
        api: tuple[TestClient, ThreadRunController], settings: Settings,
        monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctl = api
    monkeypatch.setenv("AICORP_DESKTOP", "1")
    opened = _spy_open_folder(monkeypatch)
    run_id = _start(client, ctl)
    folder = settings.workspaces_dir / run_id
    if folder.exists():  # planning-only run: make sure none exists yet
        import shutil
        shutil.rmtree(folder)
    assert client.post(f"/api/runs/{run_id}/open-folder", json={}).status_code == 409
    assert opened == []


def test_open_folder_rejects_bad_run_id(
        api: tuple[TestClient, ThreadRunController],
        monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = api
    monkeypatch.setenv("AICORP_DESKTOP", "1")
    opened = _spy_open_folder(monkeypatch)
    r = client.post("/api/runs/..%5C..%5Cx/open-folder", json={})
    assert r.status_code in (404, 422)
    assert opened == []
