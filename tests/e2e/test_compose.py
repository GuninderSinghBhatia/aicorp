"""Cloud stack Task 3: the docker compose stack end to end (docker/compose.yaml).

Slow and needs Docker: skipped unless AICORP_COMPOSE_TESTS=1 (and marked `compose`).
Each test brings up its own compose project (separate volumes) and removes it after.

    AICORP_COMPOSE_TESTS=1 uv run pytest tests/e2e/test_compose.py -q
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.compose,
    pytest.mark.skipif(os.environ.get("AICORP_COMPOSE_TESTS") != "1",
                       reason="set AICORP_COMPOSE_TESTS=1 to run the docker compose tests"),
    pytest.mark.skipif(shutil.which("docker") is None, reason="docker is not installed"),
]

DOCKER_DIR = Path(__file__).resolve().parents[2] / "docker"
PORT = int(os.environ.get("AICORP_COMPOSE_TEST_PORT", "8799"))  # not the desktop app's 8765
BASE = f"http://127.0.0.1:{PORT}"


class Stack:
    def __init__(self, name: str, *, fake: bool, api_key: str = "") -> None:
        self.name = name
        self.token = secrets.token_hex(16)
        self.env = {**os.environ, "POSTGRES_PASSWORD": secrets.token_hex(12),
                    "AICORP_API_TOKEN": self.token, "AICORP_FAKE": "1" if fake else "0",
                    "ANTHROPIC_API_KEY": api_key, "AICORP_JOB_LEASE_S": "10",
                    "AICORP_PORT": str(PORT)}

    def compose(self, *args: str, check: bool = True, timeout: float = 900) -> str:
        proc = subprocess.run(["docker", "compose", "-p", self.name, *args], cwd=DOCKER_DIR,
                              env=self.env, capture_output=True, text=True, timeout=timeout)
        if check and proc.returncode != 0:
            raise AssertionError(f"docker compose {' '.join(args)} failed:\n{proc.stderr}")
        return proc.stdout

    def up(self) -> None:
        self.compose("up", "-d", "--build", "--wait", "postgres", "redis")
        self.compose("up", "-d", "--build")
        self.wait_health()

    def down(self) -> None:
        self.compose("down", "-v", "--remove-orphans", check=False)

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(BASE + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def wait_health(self, timeout_s: float = 180) -> dict:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                status, body = self.call("GET", "/api/health")
                if status == 200 and body.get("mode") == "cloud":
                    return body
            except OSError:
                pass
            time.sleep(2)
        raise AssertionError("the api never answered /api/health")

    def status(self, run_id: str) -> str:
        return self.call("GET", f"/api/runs/{run_id}")[1].get("status", "")

    def wait_status(self, run_id: str, want: set[str], timeout_s: float = 600) -> str:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            status = self.status(run_id)
            if status in want:
                return status
            if status == "running":  # the demo's meeting seats: skip them, as the owner may
                self.call("POST", f"/api/runs/{run_id}/say",
                          {"skip": True, "skip_meetings": True})
            time.sleep(3)
        raise AssertionError(f"run {run_id} never reached {want} (last: {self.status(run_id)})")


@pytest.fixture
def fake_stack(request):
    stack = Stack(f"aicorp-test-{secrets.token_hex(3)}", fake=True)
    request.addfinalizer(stack.down)
    stack.up()
    return stack


def _start_and_approve(stack: Stack) -> str:
    status, body = stack.call("POST", "/api/runs", {"goal": "A todo app",
                                                    "request_id": secrets.token_hex(8)})
    assert status == 202, body
    run_id = body["run_id"]
    stack.wait_status(run_id, {"awaiting_approval"})
    status, body = stack.call("POST", f"/api/runs/{run_id}/approve", {"approved": True})
    assert status == 202, body
    return run_id


def test_compose_fake_run_finishes(fake_stack):
    assert fake_stack.wait_health()["workers"] >= 1
    run_id = _start_and_approve(fake_stack)
    assert fake_stack.wait_status(run_id, {"finished", "failed", "halted"}) == "finished"


def test_worker_kill_resumes(fake_stack):
    run_id = _start_and_approve(fake_stack)
    time.sleep(3)  # the team is working on a worker
    fake_stack.compose("kill", "worker")
    fake_stack.compose("up", "-d", "worker")
    # The lease (10 s here) runs out and a worker continues the run from its checkpoint.
    assert fake_stack.wait_status(run_id, {"finished", "failed", "halted"}) == "finished"


def test_ui_explains_missing_key(request):
    stack = Stack(f"aicorp-test-{secrets.token_hex(3)}", fake=False)
    request.addfinalizer(stack.down)
    stack.up()
    assert stack.wait_health()["api_key"] is False
    status, body = stack.call("POST", "/api/runs", {"goal": "x"})
    assert status == 400
    assert body["detail"] == ("cloud runs need an Anthropic API key: set ANTHROPIC_API_KEY "
                              "in .env")
