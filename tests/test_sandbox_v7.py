"""V7 S1 Sandbox: per-agent sandboxes, limits, destroy paths, tools, secrets (commands run
in the project folder on this computer; Docker was removed on 2026-12-03)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from aicorp.config import FAKE_MODEL, Settings
from aicorp.models.events import EventType
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run
from aicorp.runtime.fake_llm import FakeLLM
from aicorp.services import Services, build_services
from aicorp.tools.base import SANDBOX_TOOLS, ToolContext
from aicorp.workspace.sandbox import SandboxManager, SubprocessSandbox, sandbox_for

TOOLS = ["send_memo", "read_file", "write_file", "list_files", "run_shell", *SANDBOX_TOOLS]


def _settings(settings: Settings, **kw: Any) -> Settings:
    return settings.model_copy(update={"sandbox_tools": True, **kw})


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


def test_effective_limits_are_capped_by_the_ceilings(settings: Settings) -> None:
    mgr = SandboxManager(_settings(settings, sandbox_wall_s=100, sandbox_disk_mb=64))
    assert mgr.effective_limits() == {"wall_s": 100, "disk_mb": 64}
    lim = mgr.effective_limits({"cpus": 8, "wall_s": 5000, "disk_mb": 10})
    assert lim == {"wall_s": 100, "disk_mb": 10}, "lowered, never raised; unknown keys ignored"


# ---- docker argv (no daemon) -----------------------------------------------------------


# ---- limit hits ------------------------------------------------------------------------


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


def test_subprocess_sandbox_is_free(world: World) -> None:
    a = world.agent("a")
    world.call(a, "sandbox_exec", command="echo hi")
    assert world.store.agent_spent(a.id) == 0 and not world.of("sandbox.charged")


def test_subprocess_sandbox_class_default_unchanged(tmp_path: Path) -> None:
    sb = SubprocessSandbox(tmp_path)
    assert sb.scratch is None and sb.wall_s is None
