"""V3 S4: DockerSandbox and SandboxManager unit tests. subprocess is mocked: no daemon,
no image. The docker CLI calls (subprocess.run) are recorded; the long-running command
(subprocess.Popen) is replaced by a real local python process so pipes, timeouts and
kills behave for real."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from aicorp.config import Settings
from aicorp.errors import AicorpError
from aicorp.workspace import sandbox as sb_mod
from aicorp.workspace.sandbox import (
    CONTAINER_ENV,
    DockerSandbox,
    SandboxManager,
    SubprocessSandbox,
    container_name,
    docker_available,
    host_path,
)

SECRET = "supersecretvalue-1234567890"


class FakeDocker:
    """Records docker CLI calls. `run` answers the short commands; `Popen` swaps the
    docker argv for `python -c <script>` (default: print 'hello', exit 0)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[list[str]] = []
        self.popen_argv: list[list[str]] = []
        self.script = "print('hello')"
        self.run_rc = 0
        self.run_stderr = ""
        self.info_rc = 0
        real_popen = subprocess.Popen

        def fake_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            self.calls.append(list(argv))
            if argv[:2] == ["docker", "info"]:
                return subprocess.CompletedProcess(argv, self.info_rc, "27.3.1\n", "")
            if argv[:3] == ["docker", "run", "-d"]:
                return subprocess.CompletedProcess(argv, self.run_rc, "cid\n",
                                                   self.run_stderr)
            return subprocess.CompletedProcess(argv, 0, "", "")

        def fake_popen(argv: list[str], **kw: Any) -> subprocess.Popen[bytes]:
            self.popen_argv.append(list(argv))
            assert "env" not in kw, "the docker client must not get a custom env"
            return real_popen([sys.executable, "-c", self.script], **kw)

        monkeypatch.setattr(sb_mod.subprocess, "run", fake_run)
        monkeypatch.setattr(sb_mod.subprocess, "Popen", fake_popen)

    def verbs(self) -> list[str]:
        return [" ".join(c[1:3]) if c[1] == "run" else c[1] for c in self.calls]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    return FakeDocker(monkeypatch)


@pytest.fixture
def ws(settings: Settings) -> Path:
    root = settings.workspaces_dir / "run-ABC"
    root.mkdir(parents=True)
    return root


def _sandbox(settings: Settings, ws: Path) -> DockerSandbox:
    return DockerSandbox("run-ABC", ws, settings)


def _value(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


# ---- argv ---------------------------------------------------------------------------


def test_container_name_is_lowercased_and_safe() -> None:
    assert container_name("Run-ABC") == "aicorp-run-abc"
    assert container_name("a b/c") == "aicorp-a-b-c"


def test_start_argv_has_isolation_flags(settings: Settings, ws: Path) -> None:
    settings.sandbox_cpus, settings.sandbox_memory = "2", "512m"
    argv = _sandbox(settings, ws).start_argv()
    assert argv[:4] == ["docker", "run", "-d", "--name"]
    assert _value(argv, "--name") == "aicorp-run-abc"
    assert _value(argv, "--network") == "none"
    assert _value(argv, "--cpus") == "2"
    assert _value(argv, "--memory") == "512m"
    assert _value(argv, "--pids-limit") == "256"
    assert "--read-only" in argv
    assert _value(argv, "--tmpfs") == "/tmp"
    assert _value(argv, "--security-opt") == "no-new-privileges"
    assert _value(argv, "--cap-drop") == "ALL"
    assert _value(argv, "-w") == "/workspace"
    assert argv[-3:] == [settings.sandbox_image, "sleep", "infinity"]
    # exactly one mount: the workspace, read-write at /workspace
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
    assert mounts == [f"{host_path(ws)}:/workspace"]
    joined = " ".join(argv)
    assert host_path(settings.home) + ":" not in joined
    assert "tester" not in joined and "sqlite" not in joined
    assert "-e" not in argv and "--env-file" not in argv and "--privileged" not in argv


def test_host_path_format(tmp_path: Path) -> None:
    hp = host_path(tmp_path)
    assert "\\" not in hp
    if sys.platform == "win32":
        assert hp[1] == ":" and hp[2] == "/"  # D:/... as Docker Desktop expects
    else:
        assert hp.startswith("/")


def test_exec_argv_env_is_fixed_not_host(settings: Settings, ws: Path,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    monkeypatch.setenv("AICORP_HOME", str(settings.home))
    argv = _sandbox(settings, ws).exec_argv("pytest -q", cwd="pkg/sub")
    assert argv[:2] == ["docker", "exec"]
    envs = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
    assert envs == [f"{k}={v}" for k, v in CONTAINER_ENV.items()]
    assert set(CONTAINER_ENV) == {"PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING", "HOME"}
    assert _value(argv, "-w") == "/workspace/pkg/sub"
    assert argv[-4:] == ["aicorp-run-abc", "sh", "-c", "pytest -q"]
    assert SECRET not in " ".join(argv) and "AICORP" not in " ".join(argv)


def test_cwd_cannot_escape(settings: Settings, ws: Path, fake: FakeDocker) -> None:
    sb = _sandbox(settings, ws)
    with pytest.raises(AicorpError):
        sb.exec_argv("ls", cwd="../..")
    res = sb.run("ls", timeout_s=5, output_cap=1000, cwd="a/../../x")
    assert res.exit_code == 125 and "escapes" in res.output
    assert fake.popen_argv == []


def test_workspace_containing_home_is_refused(settings: Settings) -> None:
    with pytest.raises(AicorpError, match="refusing"):
        DockerSandbox("r1", settings.home, settings)
    with pytest.raises(AicorpError, match="refusing"):
        DockerSandbox("r1", settings.home.parent, settings)


# ---- run / lifecycle ----------------------------------------------------------------


def test_lazy_start_then_exec(settings: Settings, ws: Path, fake: FakeDocker) -> None:
    sb = _sandbox(settings, ws)
    assert fake.calls == []  # nothing until the first command
    res = sb.run("echo hello", timeout_s=10, output_cap=1000)
    assert res.exit_code == 0 and res.output.strip() == "hello"
    assert fake.verbs() == ["rm", "run -d"]
    assert fake.calls[0] == ["docker", "rm", "-f", "aicorp-run-abc"]
    assert fake.popen_argv[0][:2] == ["docker", "exec"]
    sb.run("echo again", timeout_s=10, output_cap=1000)
    assert fake.verbs() == ["rm", "run -d"]  # started once
    assert len(fake.popen_argv) == 2


def test_start_failure_is_reported(settings: Settings, ws: Path, fake: FakeDocker) -> None:
    fake.run_rc, fake.run_stderr = 125, "Unable to find image 'aicorp-sandbox:py313'"
    res = _sandbox(settings, ws).run("echo hi", timeout_s=5, output_cap=1000)
    assert res.exit_code == 125 and "Unable to find image" in res.output
    assert fake.popen_argv == []


def test_output_is_capped_from_tail_and_redacted(settings: Settings, ws: Path,
                                                  fake: FakeDocker,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_API_KEY", SECRET)
    fake.script = f"print('x' * 5000); print('{SECRET}'); print('END')"
    res = _sandbox(settings, ws).run("noisy", timeout_s=10, output_cap=200)
    assert "truncated" in res.output and res.output.rstrip().endswith("END")
    assert SECRET not in res.output and "[REDACTED]" in res.output


def test_timeout_kills_the_container(settings: Settings, ws: Path, fake: FakeDocker) -> None:
    sb = _sandbox(settings, ws)
    fake.script = "import time; time.sleep(30)"
    t0 = time.monotonic()
    res = sb.run("sleep 30", timeout_s=1, output_cap=1000)
    assert time.monotonic() - t0 < 10
    assert res.exit_code == -1 and res.timed_out and not res.killed
    assert ["docker", "kill", "aicorp-run-abc"] in fake.calls
    # the container is recreated lazily on the next command
    fake.script = "print('ok')"
    fake.calls.clear()
    assert sb.run("echo ok", timeout_s=10, output_cap=1000).exit_code == 0
    assert fake.verbs() == ["rm", "run -d"]


def test_kill_switch_kills_the_container(settings: Settings, ws: Path,
                                         fake: FakeDocker) -> None:
    sb = _sandbox(settings, ws)
    fake.script = "import time; time.sleep(30)"
    stop = threading.Event()
    threading.Timer(0.6, stop.set).start()
    t0 = time.monotonic()
    res = sb.run("sleep 30 &", timeout_s=60, output_cap=1000, should_stop=stop.is_set)
    assert time.monotonic() - t0 < 10
    assert res.exit_code == -1 and res.killed and not res.timed_out
    assert "kill switch" in res.output
    assert ["docker", "kill", "aicorp-run-abc"] in fake.calls


def test_ro_mounts_use_short_lived_container(settings: Settings, ws: Path,
                                             fake: FakeDocker, tmp_path: Path) -> None:
    hidden = settings.tester_dir / "run-ABC" / "hidden"
    hidden.mkdir(parents=True)
    sb = _sandbox(settings, ws)
    assert sb.mount_path("hidden") == "/mnt/hidden"
    res = sb.run("pytest /mnt/hidden", timeout_s=10, output_cap=1000,
                 ro_mounts={"hidden": hidden})
    assert res.exit_code == 0
    argv = fake.popen_argv[-1]
    assert argv[:4] == ["docker", "run", "--rm", "--name"]
    assert _value(argv, "--name").startswith("aicorp-run-abc-x")
    assert _value(argv, "--network") == "none" and "--read-only" in argv
    assert _value(argv, "--cap-drop") == "ALL"
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
    # Contract: with ro_mounts the workspace is READ-ONLY too (team code imported by a
    # hidden test must not copy /mnt/hidden into the workspace); /tmp is a writable tmpfs.
    assert mounts == [f"{host_path(ws)}:/workspace:ro", f"{host_path(hidden)}:/mnt/hidden:ro"]
    assert _value(argv, "--tmpfs") == "/tmp"
    assert "HOME=/tmp" in [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
    envs = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
    assert envs == [f"{k}={v}" for k, v in CONTAINER_ENV.items()]
    assert argv[-3:] == ["sh", "-c", "pytest /mnt/hidden"]
    # the run container itself never got the hidden mount
    start = next(c for c in fake.calls if c[:3] == ["docker", "run", "-d"])
    assert host_path(hidden) not in " ".join(start)
    with pytest.raises(AicorpError):
        sb.run("x", timeout_s=1, output_cap=10, ro_mounts={"../etc": hidden})


def test_ro_mount_timeout_kills_only_the_oneshot(settings: Settings, ws: Path,
                                                 fake: FakeDocker, tmp_path: Path) -> None:
    sb = _sandbox(settings, ws)
    fake.script = "import time; time.sleep(30)"
    res = sb.run("slow", timeout_s=1, output_cap=1000, ro_mounts={"m": tmp_path})
    assert res.timed_out
    kills = [c for c in fake.calls if c[1] == "kill"]
    assert kills == [["docker", "kill", "aicorp-run-abc-x1"]]


def test_ro_mount_kill_switch_kills_everything(settings: Settings, ws: Path,
                                               fake: FakeDocker, tmp_path: Path) -> None:
    sb = _sandbox(settings, ws)
    fake.script = "import time; time.sleep(30)"
    res = sb.run("slow", timeout_s=60, output_cap=1000, ro_mounts={"m": tmp_path},
                 should_stop=lambda: True)
    assert res.killed
    kills = [c[2] for c in fake.calls if c[1] == "kill"]
    assert kills == ["aicorp-run-abc-x1", "aicorp-run-abc"]


def test_close_removes_the_container(settings: Settings, ws: Path, fake: FakeDocker) -> None:
    sb = _sandbox(settings, ws)
    sb.run("echo hi", timeout_s=10, output_cap=100)
    fake.calls.clear()
    sb.close()
    assert fake.calls == [["docker", "rm", "-f", "aicorp-run-abc"]]
    res = sb.run("echo hi", timeout_s=10, output_cap=100)  # no resurrection after finish
    assert res.exit_code == 125 and "closed" in res.output
    assert not any(c[:3] == ["docker", "run", "-d"] for c in fake.calls)


def test_docker_cli_missing(settings: Settings, ws: Path,
                            monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **kw: Any) -> Any:
        raise FileNotFoundError("docker")

    monkeypatch.setattr(sb_mod.subprocess, "run", boom)
    sb = _sandbox(settings, ws)
    assert sb.run("echo", timeout_s=1, output_cap=100).exit_code == 125
    sb.close()  # does not raise
    assert docker_available() is False


# ---- docker_available / manager -----------------------------------------------------


def test_docker_available(fake: FakeDocker) -> None:
    assert docker_available() is True
    assert fake.calls[-1] == ["docker", "info", "--format", "{{.ServerVersion}}"]
    fake.info_rc = 1
    assert docker_available() is False


def test_docker_available_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def slow(argv: list[str], **kw: Any) -> Any:
        seen.update(kw)
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(sb_mod.subprocess, "run", slow)
    assert docker_available() is False
    assert seen["timeout"] == 5.0


@pytest.mark.parametrize(("mode", "up", "kind"), [
    ("subprocess", True, "subprocess"),
    ("docker", True, "docker"),
    ("auto", True, "docker"),
    ("auto", False, "subprocess"),
])
def test_manager_kind_resolution(settings: Settings, ws: Path,
                                 monkeypatch: pytest.MonkeyPatch,
                                 mode: str, up: bool, kind: str) -> None:
    monkeypatch.setattr(sb_mod, "docker_available", lambda: up)
    settings.sandbox = mode
    mgr = SandboxManager(settings)
    assert mgr.kind() == kind
    sb = mgr.for_run("run-ABC", ws)
    assert sb.kind == kind
    assert isinstance(sb, DockerSandbox if kind == "docker" else SubprocessSandbox)
    assert mgr.for_run("run-ABC", ws) is sb


def test_manager_docker_requested_but_down_is_an_error(
        settings: Settings, ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sb_mod, "docker_available", lambda: False)
    settings.sandbox = "docker"
    with pytest.raises(AicorpError, match="Docker daemon is not answering"):
        SandboxManager(settings).for_run("run-ABC", ws)


def test_manager_close_removes_container(settings: Settings, ws: Path, fake: FakeDocker,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    settings.sandbox = "docker"
    mgr = SandboxManager(settings)
    mgr.for_run("run-ABC", ws).run("echo", timeout_s=10, output_cap=100)
    mgr.close("run-ABC")
    assert fake.calls[-1] == ["docker", "rm", "-f", "aicorp-run-abc"]
    mgr.close("run-ABC")  # idempotent
