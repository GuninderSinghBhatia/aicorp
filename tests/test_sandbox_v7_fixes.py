"""V7 S1 review fixes: separate tester, authenticated and isolated egress, lifetime billing,
workspace disk limit, container labels / orphan gc, Host header rewrite."""

from __future__ import annotations

import base64
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aicorp.config import Settings
from aicorp.errors import ToolDenied
from aicorp.models.run import Run
from aicorp.tools.shell import ShellResult
from aicorp.workspace import sandbox as sb_mod
from aicorp.workspace.egress import EgressProxy
from aicorp.workspace.sandbox import (
    DockerSandbox,
    MeteredSandbox,
    SubprocessSandbox,
    WorkspaceGuard,
    network_create_argv,
    network_gateway_argv,
)
from tests.test_sandbox_v7 import FakeDockerBox, World, _docker, _metered, clock  # noqa: F401

# ---- 1. tester always separate ---------------------------------------------------------


def test_tester_container_is_its_own_even_without_per_agent(settings: Settings,
                                                            tmp_path: Path) -> None:
    sb = _docker(settings, tmp_path, owner="tester")
    argv = sb.start_argv()
    assert argv[argv.index("--name") + 1] == "aicorp-run-1-tester"
    team = _docker(settings, tmp_path)
    assert team.name == "aicorp-run-1" and team.name != sb.name


def test_docker_tester_not_the_team_container(settings: Settings,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(settings, sandbox="docker")  # per-agent OFF
    monkeypatch.setattr(sb_mod, "docker_available", lambda: True)
    made: list[str] = []

    def fake(run_id: str, root: Path, owner: str, lim: dict[str, Any]) -> Any:
        made.append(owner)
        return FakeDockerBox([0.0])

    monkeypatch.setattr(w.mgr, "_docker_owner", fake)
    team = SimpleNamespace(kind="docker", close=lambda: None)
    monkeypatch.setattr(w.mgr, "_docker", lambda run_id, root: team)
    root = w.svc.workspaces.get(w.run.id).root
    assert w.mgr.for_owner(w.run.id, root, "builder-1")._inner is team  # shared
    t = w.mgr.for_owner(w.run.id, root, "tester")
    assert made == ["tester"] and t is not team


# ---- 2. egress auth, isolation, Host rewrite ---------------------------------------------


def test_network_argv_is_internal_with_icc_off() -> None:
    argv = network_create_argv("aicorp-egress")
    assert "--internal" in argv
    assert "com.docker.network.bridge.enable_icc=false" in argv and argv[-1] == "aicorp-egress"
    assert network_gateway_argv("aicorp-egress")[:3] == ["docker", "network", "inspect"]


def _ask(port: int, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.sendall(request)
        data = b""
        while chunk := s.recv(65536):
            data += chunk
        return data


def test_proxy_requires_credentials() -> None:
    seen: list[tuple[str, int, str]] = []
    proxy = EgressProxy(["pypi.org"], auth="aicorp:s3cret", block_private=False,
                        on_deny=lambda h, p, w: seen.append((h, p, w))).start()
    try:
        out = _ask(proxy.port, b"CONNECT pypi.org:443 HTTP/1.1\r\n\r\n")
        assert out.startswith(b"HTTP/1.1 407") and b"Proxy-Authenticate" in out
        assert seen and seen[0][2] == "proxy authentication required"
        bad = base64.b64encode(b"aicorp:wrong")
        out = _ask(proxy.port, b"CONNECT pypi.org:443 HTTP/1.1\r\nProxy-Authorization: Basic "
                   + bad + b"\r\n\r\n")
        assert out.startswith(b"HTTP/1.1 407")
        good = base64.b64encode(b"aicorp:s3cret")
        # authenticated but denied by the allowlist -> 403, not 407
        out = _ask(proxy.port, b"CONNECT evil.com:443 HTTP/1.1\r\nProxy-Authorization: Basic "
                   + good + b"\r\n\r\n")
        assert out.startswith(b"HTTP/1.1 403")
    finally:
        proxy.stop()


def test_manager_proxy_url_carries_a_random_credential(settings: Settings,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(settings, sandbox_network_allow=["pypi.org"])
    monkeypatch.setattr(w.mgr, "_ensure_network", lambda: None)
    url = w.mgr._proxy_url()
    try:
        assert url is not None and url.startswith("http://aicorp:") and "@host.docker.internal:" in url
        assert w.mgr._proxy.host == "127.0.0.1"  # narrowest bind when no gateway is known
        w2 = World(settings.model_copy(update={"home": settings.home / "b"}),
                   sandbox_network_allow=["pypi.org"])
        assert w2.mgr._proxy_cred != w.mgr._proxy_cred
        port = w.mgr._proxy.port
        assert _ask(port, b"CONNECT pypi.org:443 HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 407")
    finally:
        w.mgr.stop_proxy()


def test_manager_binds_the_gateway_when_known(settings: Settings,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(settings, sandbox_network_allow=["pypi.org"])
    monkeypatch.setattr(w.mgr, "_ensure_network", lambda: "127.0.0.1")
    try:
        url = w.mgr._proxy_url()
        assert url is not None and "@127.0.0.1:" in url and w.mgr._proxy.host == "127.0.0.1"
    finally:
        w.mgr.stop_proxy()


class _HostEcho(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = ("host=" + str(self.headers.get("Host"))).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a: object) -> None:
        return None


def test_host_header_is_rewritten_to_the_url_authority() -> None:
    srv = HTTPServer(("127.0.0.1", 0), _HostEcho)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    proxy = EgressProxy([f"localhost:{port}"], block_private=False).start()
    try:
        out = _ask(proxy.port, (f"GET http://localhost:{port}/x HTTP/1.1\r\n"
                                "Host: some-other-domain.example\r\n\r\n").encode())
        assert out.endswith(f"host=localhost:{port}".encode()), out
        assert b"some-other-domain" not in out
    finally:
        proxy.stop()
        srv.shutdown()
        srv.server_close()


# ---- 3. billing covers the container lifetime -------------------------------------------


@pytest.fixture
def life(settings: Settings, monkeypatch: pytest.MonkeyPatch, clock: list[float]) -> Any:  # noqa: F811
    w = World(settings, cap=100.0, sandbox_per_agent=True, sandbox="docker",
              sandbox_usd_per_second=0.01)
    monkeypatch.setattr(sb_mod, "docker_available", lambda: True)
    box = FakeDockerBox(clock)
    box.read_scratch = lambda rel: "data"  # type: ignore[attr-defined]
    box.write_scratch = lambda rel, c: None  # type: ignore[attr-defined]
    monkeypatch.setattr(w.mgr, "_docker_owner", lambda *a, **k: box)
    a = w.agent("a", budget=50.0)
    root = w.svc.workspaces.get(w.run.id).root
    sb = w.mgr.for_owner(w.run.id, root, a.id)
    assert isinstance(sb, MeteredSandbox)
    return SimpleNamespace(w=w, a=a, box=box, sb=sb, clock=clock)


def test_background_time_between_commands_is_billed(life: Any) -> None:
    w, a, sb, clock = life.w, life.a, life.sb, life.clock
    life.box.seconds = 1.0
    sb.run("start-background-job &", timeout_s=60, output_cap=100)  # 1 s exec
    clock[0] += 100.0  # the background process keeps running, no command in flight
    sb.run("true", timeout_s=60, output_cap=100)
    assert w.store.agent_spent(a.id) == pytest.approx((1.0 + 100.0 + 1.0) * 0.01)


def test_container_start_and_destroy_are_billed(life: Any) -> None:
    w, a, clock = life.w, life.a, life.clock
    clock[0] += 5.0  # creation -> first use (the start)
    life.sb.run("true", timeout_s=60, output_cap=100)
    assert w.store.agent_spent(a.id) == pytest.approx(0.05)
    clock[0] += 30.0  # idle with a background process, then the sandbox is destroyed
    assert w.mgr.destroy_owner(w.run.id, a.id, "fired")
    assert w.store.agent_spent(a.id) == pytest.approx(0.35)


def test_scratch_access_is_billed(life: Any) -> None:
    w, a, clock = life.w, life.a, life.clock
    clock[0] += 20.0
    assert life.sb.read_scratch("x") == "data"
    assert w.store.agent_spent(a.id) == pytest.approx(0.2)
    clock[0] += 10.0
    life.sb.write_scratch("x", "y")
    assert w.store.agent_spent(a.id) == pytest.approx(0.3)


def test_budget_exhaustion_destroys_the_container(life: Any) -> None:
    w, a, clock = life.w, life.a, life.clock
    clock[0] += 100000.0  # a background process ran "forever"
    res = life.sb.run("true", timeout_s=60, output_cap=100)
    assert res.exit_code == 125 and "budget" in res.output
    assert w.store.agent_spent(a.id) <= 50.0 + 1e-9  # never past the agent's budget
    assert not w.mgr.owner_sandbox_exists(w.run.id, a.id)
    assert w.of("sandbox.destroyed")
    assert w.of("sandbox.limit_hit")[-1].payload["limit"] == "budget"


def test_scratch_refuses_when_budget_is_gone(life: Any) -> None:
    life.clock[0] += 100000.0
    with pytest.raises(ToolDenied):
        life.sb.read_scratch("x")


def test_subprocess_stays_free(settings: Settings) -> None:
    w = World(settings, sandbox_per_agent=True, sandbox_usd_per_second=5.0)
    a = w.agent("a")
    w.call(a, "sandbox_exec", command="echo hi")
    w.mgr.destroy_owner(w.run.id, a.id, "x")
    assert w.store.agent_spent(a.id) == 0


# ---- 4. workspace disk limit -------------------------------------------------------------


def test_workspace_guard_refuses_until_under_limit(tmp_path: Path) -> None:
    size = [1.0]
    events: list[tuple[str, dict[str, Any]]] = []
    sb = SubprocessSandbox(tmp_path, owner="a1", workspace_mb=10, size_fn=lambda _r: size[0],
                           on_event=lambda t, p: events.append((t, p)))
    ok = sb.run("echo one", timeout_s=20, output_cap=1000)
    assert ok.exit_code == 0 and not events
    size[0] = 50.0  # the command grew the workspace past the limit
    hit = sb.run("echo two", timeout_s=20, output_cap=1000)
    assert "disk limit" in hit.output
    assert events[-1][0] == "sandbox.limit_hit" and events[-1][1]["limit"] == "disk"
    assert events[-1][1]["agent"] == "a1" and events[-1][1]["scope"] == "workspace"
    refused = sb.run("echo three", timeout_s=20, output_cap=1000)
    assert refused.exit_code == 125 and "over the 10 MB limit" in refused.output
    assert sb.run("rm -rf big", timeout_s=20, output_cap=1000).exit_code != 125  # may free
    size[0] = 2.0
    assert sb.run("echo four", timeout_s=20, output_cap=1000).exit_code == 0


def test_guard_unit() -> None:
    g = WorkspaceGuard(Path("."), 5, lambda _r: 9.0, "o", lambda t, p: None)
    assert g.before("echo") is None
    g.after(ShellResult(0, "", False))
    assert g.before("echo") is not None and g.before("git clean -fdx") is None


def test_setting_default(settings: Settings) -> None:
    assert settings.sandbox_workspace_mb == 2048


# ---- 5. labels, orphans, one-shots -------------------------------------------------------


def test_containers_are_labelled(settings: Settings, tmp_path: Path) -> None:
    sb = _docker(settings, tmp_path, owner="a1")
    argv = sb.start_argv()
    assert "aicorp.run=Run-1" in argv and "aicorp.owner=a1" in argv
    assert any(a.startswith("aicorp.home=") for a in argv)
    one = sb.oneshot_argv("n", "true", {})
    assert "aicorp.run=Run-1" in one and "aicorp.owner=a1" in one


def test_gc_orphans_removes_terminal_and_unknown_runs(settings: Settings,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(settings)
    done = w.store.create_run(Run(goal="old", company_budget_usd=1.0))
    w.store.set_run_status(done.id, "finished", actor_id="system", reason="t")
    live = w.run.id
    ps = f"c1 {done.id}\nc2 {live}\nc3 NO-SUCH-RUN\n"
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kw: Any) -> Any:
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=ps if argv[1] == "ps" else "", stderr="")

    monkeypatch.setattr(sb_mod, "docker_available", lambda: True)
    monkeypatch.setattr(sb_mod.subprocess, "run", fake_run)
    assert w.mgr.gc_orphans() == 2
    removed = [c[-1] for c in calls if c[1] == "rm"]
    assert removed == ["c1", "c3"]
    assert any("label=aicorp.home=" in a for c in calls for a in c)


def test_gc_orphans_is_a_noop_without_docker(settings: Settings,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(settings)
    monkeypatch.setattr(sb_mod, "docker_available", lambda: False)
    assert w.mgr.gc_orphans() == 0


def test_close_removes_inflight_oneshot_containers(settings: Settings, tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    sb = _docker(settings, tmp_path, owner="a1")
    sb._oneshots.add("aicorp-run-1-a1-x7")
    cmds: list[tuple[str, ...]] = []

    def fake_docker(*args: str, timeout: float = 60) -> Any:
        cmds.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(DockerSandbox, "_docker", staticmethod(fake_docker))
    sb.close()
    assert ("rm", "-f", "aicorp-run-1-a1-x7") in cmds and ("rm", "-f", sb.name) in cmds
