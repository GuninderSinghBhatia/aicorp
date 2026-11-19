"""V7 S1 Sandbox: per-agent sandboxes, limits, billing, destroy paths, tools, secrets.
No Docker daemon needed: docker behaviour is tested through argv builders and fakes."""

from __future__ import annotations

import os
import types
from pathlib import Path
from typing import Any

import pytest

from aicorp.config import FAKE_MODEL, Settings
from aicorp.errors import HireDenied
from aicorp.governance.hiring import HiringManager
from aicorp.governance.ledger import BudgetLedger
from aicorp.models.events import EventType
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.services import Services, build_services
from aicorp.tools.base import SANDBOX_TOOLS, ToolContext
from aicorp.tools.shell import ShellResult
from aicorp.workspace import sandbox as sb_mod
from aicorp.workspace.sandbox import (
    DockerSandbox,
    MeteredSandbox,
    SandboxManager,
    SubprocessSandbox,
    container_name,
    parse_memory_mb,
    sandbox_for,
)

TOOLS = ["send_memo", "read_file", "write_file", "list_files", "run_shell", *SANDBOX_TOOLS]


def _settings(settings: Settings, **kw: Any) -> Settings:
    return settings.model_copy(update={"sandbox": "subprocess", "sandbox_tools": True, **kw})


class World:
    def __init__(self, settings: Settings, cap: float = 1.0, **kw: Any) -> None:
        self.settings = _settings(settings, **kw)
        self.settings.ensure_dirs()
        self.svc: Services = build_services(self.settings, llm=FakeLLM())
        self.store = self.svc.store
        self.run = self.store.create_run(Run(goal="g", company_budget_usd=cap))
        self.svc.workspaces.create(self.run.id)
        self.mgr: SandboxManager = self.svc.sandboxes  # type: ignore[assignment]
        self.events: list[Any] = []

    def agent(self, name: str, *, role: str = "builder", budget: float = 0.5) -> AgentSpec:
        return self.store.add_agent(AgentSpec(
            run_id=self.run.id, name=name, role=role, team="eng", parent_id=None,
            reports_to="owner", system_prompt="x", tools=list(TOOLS), model=FAKE_MODEL,
            budget_usd=budget, depth=1), actor_id="system")

    def ctx(self, agent: AgentSpec) -> ToolContext:
        return ToolContext(services=self.svc, run_id=self.run.id, agent=agent)

    def call(self, who: AgentSpec, tool: str, **args: Any) -> Any:
        return self.svc.tools.execute(self.ctx(who), tool, args)

    def types(self) -> list[str]:
        return [e.type.value for e in self.store.events.query(self.run.id)]

    def of(self, type_: str) -> list[Any]:
        return [e for e in self.store.events.query(self.run.id) if e.type.value == type_]


@pytest.fixture
def world(settings: Settings) -> World:
    return World(settings, sandbox_per_agent=True)


# ---- limits math -----------------------------------------------------------------------


def test_parse_memory() -> None:
    assert parse_memory_mb("1g") == 1024 and parse_memory_mb("512m") == 512
    assert parse_memory_mb(256) == 256


def test_effective_limits_are_capped_by_the_ceilings(settings: Settings) -> None:
    mgr = SandboxManager(_settings(settings, sandbox_cpus="2", sandbox_memory="1g",
                                   sandbox_wall_s=100, sandbox_disk_mb=64))
    assert mgr.effective_limits() == {"cpus": 2.0, "memory_mb": 1024, "wall_s": 100,
                                      "disk_mb": 64}
    lim = mgr.effective_limits({"cpus": 8, "memory_mb": 256, "wall_s": 5000, "disk_mb": 10})
    assert lim == {"cpus": 2.0, "memory_mb": 256, "wall_s": 100, "disk_mb": 10}


# ---- docker argv (no daemon) -----------------------------------------------------------


def _docker(settings: Settings, tmp_path: Path, **kw: Any) -> DockerSandbox:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    s = _settings(settings, sandbox="docker")
    return DockerSandbox("Run-1", ws, s, **kw)


def test_container_name_with_owner() -> None:
    assert container_name("Run-1") == "aicorp-run-1"
    assert container_name("Run-1", "Agent_X") == "aicorp-run-1-agent_x"


def test_per_agent_argv_has_scratch_tmpfs_and_limits(settings: Settings, tmp_path: Path) -> None:
    sb = _docker(settings, tmp_path, owner="a1",
                 limits={"cpus": 0.5, "memory_mb": 256, "wall_s": 30, "disk_mb": 64})
    argv = sb.start_argv()
    assert argv[argv.index("--name") + 1] == "aicorp-run-1-a1"
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--cpus") + 1] == "0.5"
    assert argv[argv.index("--memory") + 1] == "256m"
    assert any(a.startswith("/scratch:rw,size=64m") for a in argv)
    assert sb.wall_s == 30


def test_shared_argv_is_unchanged_without_an_owner(settings: Settings, tmp_path: Path) -> None:
    sb = _docker(settings, tmp_path)
    argv = sb.start_argv()
    assert not any("/scratch" in a for a in argv)
    assert argv[argv.index("--name") + 1] == "aicorp-run-1" and sb.wall_s is None


def test_network_allowlist_wiring_and_no_secret_env(settings: Settings, tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-planted-secret-value-123456")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "b" * 36)
    sb = _docker(settings, tmp_path, owner="a1", proxy_url="http://host.docker.internal:3128")
    argv = sb.start_argv()
    assert argv[argv.index("--network") + 1] == "aicorp-egress"
    assert "host.docker.internal:host-gateway" in argv
    env_args = sb._env_args()
    assert "HTTPS_PROXY=http://host.docker.internal:3128" in env_args
    joined = " ".join(sb.exec_argv("echo hi") + sb.start_argv() + env_args)
    assert "sk-planted" not in joined and "ghp_" not in joined
    names = {e.split("=", 1)[0] for e in env_args if "=" in e}
    assert names <= {"PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING", "HOME", "HTTP_PROXY",
                     "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY"}


def test_no_proxy_means_network_none(settings: Settings, tmp_path: Path) -> None:
    sb = _docker(settings, tmp_path, owner="a1")
    argv = sb.start_argv()
    assert argv[argv.index("--network") + 1] == "none" and "--add-host" not in argv


# ---- limit hits ------------------------------------------------------------------------


def test_scan_limits_reports_memory_kill_and_disk() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def emit(t: str, p: dict[str, Any]) -> None:
        seen.append((t, p))

    res = sb_mod.scan_limits(ShellResult(137, "boom", False), timeout_s=5, owner="a1",
                             kind="docker", emit=emit)
    assert "memory limit" in res.output and seen[-1] == (
        "sandbox.limit_hit", {"limit": "memory", "agent": "a1"})
    res = sb_mod.scan_limits(ShellResult(1, "No space left on device", False), timeout_s=5,
                             owner="a1", kind="docker", emit=emit)
    assert seen[-1][1]["limit"] == "disk" and "disk limit" in res.output
    # subprocess exit 137 is not a memory kill
    n = len(seen)
    sb_mod.scan_limits(ShellResult(137, "", False), timeout_s=5, owner="a1", kind="subprocess",
                       emit=emit)
    assert len(seen) == n


def test_timeout_emits_limit_hit_and_tells_the_agent(world: World) -> None:
    a = world.agent("b1")
    py = '"%s" -c "import time; time.sleep(30)"' % os.sys.executable
    world.mgr.create(world.run.id, world.svc.workspaces.get(world.run.id).root, a.id,
                     {"wall_s": 1})
    out = world.call(a, "sandbox_exec", command=py, timeout=60)
    assert out.ok and "timed out" in out.output and "LIMIT HIT" in out.output
    hits = world.of("sandbox.limit_hit")
    assert hits and hits[0].payload["limit"] == "time" and hits[0].payload["agent"] == a.id


# ---- per-agent sandboxes ---------------------------------------------------------------


def test_one_sandbox_per_owner_and_tester_separate(world: World) -> None:
    root = world.svc.workspaces.get(world.run.id).root
    a, b = world.agent("a"), world.agent("b")
    sa = world.mgr.for_owner(world.run.id, root, a.id)
    sb = world.mgr.for_owner(world.run.id, root, b.id)
    st = world.mgr.for_owner(world.run.id, root, "tester")
    assert world.mgr.for_owner(world.run.id, root, a.id) is sa
    assert len({id(sa), id(sb), id(st)}) == 3
    assert sandbox_for(world.svc, world.run.id, "tester") is st
    started = [e.payload.get("owner") for e in world.of("sandbox.started")]
    assert set(started) == {a.id, b.id, "tester"}


def test_per_agent_off_keeps_the_single_run_sandbox(settings: Settings) -> None:
    w = World(settings)
    root = w.svc.workspaces.get(w.run.id).root
    s1 = w.mgr.for_owner(w.run.id, root, "x")
    assert s1 is w.mgr.for_owner(w.run.id, root, "y")  # the team shares the run's sandbox
    assert s1 is w.mgr.for_run(w.run.id, root)
    assert w.mgr.destroy_owner(w.run.id, "x", "r") is False
    # ...but the tester ALWAYS has its own, even with per-agent mode off
    t = w.mgr.for_owner(w.run.id, root, "tester")
    assert t is not s1 and t is w.mgr.for_owner(w.run.id, root, "tester")
    assert t.owner == "tester" and not t.wall_s  # its callers set their own timeouts


def test_workspace_is_shared_scratch_is_private(world: World) -> None:
    a, b = world.agent("a"), world.agent("b")
    assert world.call(a, "sandbox_write", path="shared.txt", content="hello").ok
    assert world.call(b, "sandbox_read", path="shared.txt").output == "hello"
    assert world.call(a, "sandbox_write", path="/scratch/n/x.txt", content="mine").ok
    assert world.call(a, "sandbox_read", path="/scratch/n/x.txt").output == "mine"
    assert not world.call(b, "sandbox_read", path="/scratch/n/x.txt").ok


def test_path_traversal_and_foreign_agent_denied(world: World) -> None:
    a, b = world.agent("a"), world.agent("b")
    for bad in ("../x", "/etc/passwd", "/scratch/../x", "C:/x", "/workspace/../x"):
        assert not world.call(a, "sandbox_read", path=bad).ok, bad
        assert not world.call(a, "sandbox_write", path=bad, content="x").ok, bad
    for tool, args in (("sandbox_destroy", {}), ("sandbox_exec", {"command": "echo hi"}),
                       ("sandbox_create", {}), ("sandbox_read", {"path": "a"})):
        r = world.call(a, tool, agent_id=b.id, **args)
        assert not r.ok and "own sandbox" in r.output
    assert world.call(a, "sandbox_exec", agent_id=a.id, command="echo hi").ok


def test_exec_records_artifacts_and_redacts(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    a = world.agent("a")
    cmd = '"%s" -c "open(\'made.txt\',\'w\').write(\'x\'); print(\'ghp_\' + \'a\'*36)"' % (
        os.sys.executable)
    r = world.call(a, "sandbox_exec", command=cmd)
    assert r.ok and "exit_code=0" in r.output and "files written: made.txt" in r.output
    assert "ghp_" + "a" * 36 not in r.output
    assert any(e.type == EventType.ARTIFACT_WRITTEN for e in world.store.events.query(world.run.id))


def test_create_applies_capped_limits(world: World) -> None:
    a = world.agent("a")
    r = world.call(a, "sandbox_create", limits={"wall_s": 7, "memory_mb": 99999})
    assert r.ok and "wall=7s" in r.output
    sb = world.mgr._by_owner[(world.run.id, a.id)]
    assert sb.wall_s == 7
    assert world.mgr.effective_limits({"memory_mb": 99999})["memory_mb"] == 1024


def test_destroy_tool_and_owner_events(world: World) -> None:
    a = world.agent("a")
    world.call(a, "sandbox_exec", command="echo hi")
    r = world.call(a, "sandbox_destroy")
    assert r.ok and "destroyed" in r.output
    ev = world.of("sandbox.destroyed")
    assert len(ev) == 1 and ev[0].payload["owner"] == a.id and ev[0].payload["kind"] == "subprocess"
    assert not world.mgr.owner_sandbox_exists(world.run.id, a.id)
    assert "no sandbox" in world.call(a, "sandbox_destroy").output


def test_scratch_dir_removed_on_destroy(world: World) -> None:
    a = world.agent("a")
    world.call(a, "sandbox_write", path="/scratch/f", content="x")
    scratch = world.mgr._by_owner[(world.run.id, a.id)].scratch
    assert scratch.exists()
    world.mgr.destroy_owner(world.run.id, a.id, "test")
    assert not scratch.exists()


def test_destroy_all_destroys_every_sandbox_with_events(world: World) -> None:
    root = world.svc.workspaces.get(world.run.id).root
    a, b = world.agent("a"), world.agent("b")
    for o in (a.id, b.id, "tester"):
        world.mgr.for_owner(world.run.id, root, o)
    world.mgr.for_owner(world.run.id, root, None)  # the shared one
    assert world.mgr.destroy_all(world.run.id, "kill") == 4
    assert len(world.of("sandbox.destroyed")) == 4
    assert world.mgr.destroy_all(world.run.id, "again") == 0


def test_end_run_destroys_sandboxes(world: World) -> None:
    from aicorp.runtime.run_ops import end_run

    a = world.agent("a")
    world.call(a, "sandbox_exec", command="echo hi")
    end_run(world.svc, world.run.id, "halted", actor_id="system", reason="kill switch")
    assert world.of("sandbox.destroyed")


def test_hr_retire_destroys_the_agents_sandbox(world: World) -> None:
    ceo = world.store.add_agent(AgentSpec(
        run_id=world.run.id, name="ceo", role="ceo", team="exec", parent_id=None,
        reports_to="owner", system_prompt="x", tools=["send_memo"], model=FAKE_MODEL,
        budget_usd=0.5, depth=0, can_hire=True, max_children=3), actor_id="system")
    child = world.store.add_agent(AgentSpec(
        run_id=world.run.id, name="kid", role="builder", team="eng", parent_id=ceo.id,
        reports_to=ceo.id, system_prompt="x", tools=list(TOOLS), model=FAKE_MODEL,
        budget_usd=0.1, depth=1), actor_id="system")
    world.call(child, "sandbox_exec", command="echo hi")
    assert world.mgr.owner_sandbox_exists(world.run.id, child.id)
    world.svc.hiring.retire(child.id, actor_id="system", reason="fired")
    assert not world.mgr.owner_sandbox_exists(world.run.id, child.id)
    assert [e.payload["owner"] for e in world.of("sandbox.destroyed")] == [child.id]


def _ceo_and_kid(world: World, depth: int = 1) -> tuple[AgentSpec, AgentSpec]:
    ceo = world.store.add_agent(AgentSpec(
        run_id=world.run.id, name="ceo", role="ceo", team="exec", parent_id=None,
        reports_to="owner", system_prompt="x", tools=["request_retire", *TOOLS],
        model=FAKE_MODEL, budget_usd=0.5, depth=0, can_hire=True, max_children=3),
        actor_id="system")
    kid = world.store.add_agent(AgentSpec(
        run_id=world.run.id, name="kid", role="builder", team="eng", parent_id=ceo.id,
        reports_to=ceo.id, system_prompt="x", tools=list(TOOLS), model=FAKE_MODEL,
        budget_usd=0.1, depth=depth), actor_id="system")
    return ceo, kid


def test_request_retire_destroys_the_sandbox(world: World) -> None:
    ceo, kid = _ceo_and_kid(world)
    world.call(kid, "sandbox_exec", command="echo hi")
    r = world.call(ceo, "request_retire", agent="kid", reason="done")
    assert r.ok, r.output
    assert not world.mgr.owner_sandbox_exists(world.run.id, kid.id)


def test_hr_idle_to_retired_policy_destroys_the_sandbox(world: World) -> None:
    from aicorp.governance.policies import apply_hr_policies

    _, kid = _ceo_and_kid(world, depth=2)
    world.call(kid, "sandbox_exec", command="echo hi")
    world.store.set_agent_status(kid.id, "idle", actor_id="system", reason="idle at superstep 1")
    log = apply_hr_policies(world.svc, world.run.id, 100)
    assert any(line.startswith("retired: kid") for line in log), log
    assert not world.mgr.owner_sandbox_exists(world.run.id, kid.id)
    assert world.of("sandbox.destroyed")


def test_close_keeps_tester_sandbox(world: World) -> None:
    root = world.svc.workspaces.get(world.run.id).root
    a = world.agent("a")
    world.mgr.for_owner(world.run.id, root, a.id)
    t = world.mgr.for_owner(world.run.id, root, "tester")
    world.mgr.close(world.run.id)
    assert not world.mgr.owner_sandbox_exists(world.run.id, a.id)
    assert world.mgr.for_owner(world.run.id, root, "tester") is t


# ---- no secrets inside -----------------------------------------------------------------


def test_planted_secrets_never_reach_a_sandbox(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "sk-planted-secret-value-1234567890"
    gh = "ghp_" + "z" * 36
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.setenv("ANTHROPIC_API_KEY", secret)
    monkeypatch.setenv("GITHUB_TOKEN", gh)
    monkeypatch.setenv("AICORP_GITHUB_TOKEN", gh)
    monkeypatch.setenv("MY_PASSWORD", secret)
    a = world.agent("a")
    r = world.call(a, "sandbox_exec", command='"%s" -c "import os; print(sorted(os.environ))"'
                   % os.sys.executable)
    assert r.ok
    for needle in (secret, gh, "OPENAI_API_KEY", "GITHUB_TOKEN", "AICORP_GITHUB_TOKEN",
                   "MY_PASSWORD"):
        assert needle not in r.output
    # also via run_shell (shell.py passes the caller as owner)
    r2 = world.call(a, "run_shell", cmd='"%s" -c "import os; print(sorted(os.environ))"'
                    % os.sys.executable)
    assert gh not in r2.output and "GITHUB_TOKEN" not in r2.output


# ---- billing ---------------------------------------------------------------------------


class FakeDockerBox:
    kind = "docker"

    def __init__(self, clock: list[float], seconds: float = 0.0) -> None:
        self.clock, self.seconds = clock, seconds
        self.timeouts: list[float] = []

    def run(self, cmd: str, *, timeout_s: float, **kw: Any) -> ShellResult:
        self.timeouts.append(timeout_s)
        self.clock[0] += self.seconds
        return ShellResult(0, "ok", False)

    def close(self) -> None:
        return None


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    t = [1000.0]
    monkeypatch.setattr(sb_mod, "time", types.SimpleNamespace(monotonic=lambda: t[0]))
    return t


def _metered(w: World, owner: AgentSpec, box: Any) -> MeteredSandbox:
    return MeteredSandbox(box, w.mgr, w.run.id, owner.id)


def test_charge_sandbox_bills_docker_only(settings: Settings) -> None:
    w = World(settings, sandbox_usd_per_second=0.01)
    a = w.agent("a")
    ledger = BudgetLedger(w.store, w.settings)
    assert ledger.charge_sandbox(a.id, 10, kind="subprocess") is None
    assert w.store.agent_spent(a.id) == 0
    e = ledger.charge_sandbox(a.id, 10, kind="docker")
    assert e is not None and e.model == "sandbox" and e.tokens_in == 0 and e.tokens_out == 0
    assert w.store.agent_spent(a.id) == pytest.approx(0.1)
    assert w.of("budget.charged") and w.of("sandbox.charged")[0].payload["seconds"] == 10


def test_subprocess_sandbox_is_free(world: World) -> None:
    a = world.agent("a")
    world.call(a, "sandbox_exec", command="echo hi")
    assert world.store.agent_spent(a.id) == 0 and not world.of("sandbox.charged")


def test_metered_charges_actual_seconds(settings: Settings, clock: list[float]) -> None:
    w = World(settings, sandbox_usd_per_second=0.01)
    a = w.agent("a", budget=5.0)
    box = FakeDockerBox(clock, seconds=12.0)
    res = _metered(w, a, box).run("x", timeout_s=60, output_cap=1000)
    assert res.exit_code == 0 and box.timeouts == [60]
    assert w.store.agent_spent(a.id) == pytest.approx(0.12)
    assert w.mgr._billing_ledger().reserved(w.run.id) == 0
    assert w.of("sandbox.charged")


def test_timeout_capped_by_agent_budget(settings: Settings, clock: list[float]) -> None:
    w = World(settings, cap=100.0, sandbox_usd_per_second=0.01)
    a = w.agent("a", budget=0.5)  # affords 50 s
    box = FakeDockerBox(clock)
    _metered(w, a, box).run("x", timeout_s=300, output_cap=1000)
    assert box.timeouts == [50.0]


def test_timeout_capped_by_company_budget(settings: Settings, clock: list[float]) -> None:
    w = World(settings, cap=0.3, sandbox_usd_per_second=0.01)
    a = w.agent("a", budget=5.0)  # company affords 30 s
    box = FakeDockerBox(clock)
    _metered(w, a, box).run("x", timeout_s=300, output_cap=1000)
    assert box.timeouts == [30.0]


def test_company_cap_never_exceeded_by_sandbox_spend(settings: Settings,
                                                     clock: list[float]) -> None:
    w = World(settings, cap=0.3, sandbox_usd_per_second=0.01)
    a = w.agent("a", budget=5.0)
    box = FakeDockerBox(clock, seconds=1000.0)  # the command overruns its timeout
    m = _metered(w, a, box)
    m.run("x", timeout_s=300, output_cap=1000)
    assert w.store.run_spent(w.run.id) <= 0.3 + 1e-9
    res = m.run("x", timeout_s=300, output_cap=1000)  # nothing left: refused, not run
    assert res.exit_code == 125 and "budget" in res.output and len(box.timeouts) == 1
    assert w.of("sandbox.limit_hit")[-1].payload["limit"] == "budget"


def test_sandbox_spend_triggers_the_hiring_freeze(settings: Settings, clock: list[float]) -> None:
    w = World(settings, cap=1.0, sandbox_usd_per_second=0.01)
    a = w.agent("a", budget=5.0)
    _metered(w, a, FakeDockerBox(clock, seconds=85.0)).run("x", timeout_s=300, output_cap=10)
    assert w.store.run_spent(w.run.id) == pytest.approx(0.85)
    hiring = HiringManager(w.store, w.mgr._billing_ledger(), w.settings)
    with pytest.raises(HireDenied) as ei:
        hiring._check_freeze(w.run.id)
    assert ei.value.reason == "hiring_freeze"
    assert w.store.get_run(w.run.id).hiring_frozen
    assert w.of("freeze.on")


def test_tester_is_billed_to_the_tester_agent(settings: Settings, clock: list[float]) -> None:
    w = World(settings, sandbox_usd_per_second=0.01)
    t = w.agent("tester", role="tester")
    m = MeteredSandbox(FakeDockerBox(clock, seconds=10.0), w.mgr, w.run.id, "tester")
    m.run("x", timeout_s=60, output_cap=10)
    assert w.store.agent_spent(t.id) == pytest.approx(0.1)


def test_for_owner_wraps_docker_in_metered(settings: Settings, tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(settings, sandbox="docker", sandbox_per_agent=True)
    monkeypatch.setattr(sb_mod, "docker_available", lambda: True)
    clock = [0.0]
    fake = FakeDockerBox(clock)
    monkeypatch.setattr(w.mgr, "_docker_owner", lambda *a, **k: fake)
    root = w.svc.workspaces.get(w.run.id).root
    s = w.mgr.for_owner(w.run.id, root, "someone")
    assert isinstance(s, MeteredSandbox) and s.kind == "docker"
    assert w.mgr.for_owner(w.run.id, root, "someone")._inner is fake
    assert w.mgr.destroy_all(w.run.id, "end") == 1


def test_subprocess_sandbox_class_default_unchanged(tmp_path: Path) -> None:
    sb = SubprocessSandbox(tmp_path)
    assert sb.scratch is None and sb.wall_s is None
    assert parse_memory_mb("1g") == 1024
