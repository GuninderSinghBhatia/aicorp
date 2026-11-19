"""V5 S2: hardened docker sandbox. Non-root user, read-only root fs, tmpfs /tmp, all
capabilities dropped, no-new-privileges, seccomp (Docker's default profile, or a custom
one via AICORP_SANDBOX_SECCOMP), pids limit, no swap, optional gVisor via
AICORP_SANDBOX_RUNTIME. Argv tests always run; the container tests need Docker."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from aicorp.config import Settings
from aicorp.errors import AicorpError
from aicorp.workspace.sandbox import (
    SANDBOX_USER,
    DockerSandbox,
    SandboxManager,
    docker_available,
)


@pytest.fixture
def ws(settings: Settings) -> Path:
    root = settings.workspaces_dir / "run-H"
    root.mkdir(parents=True)
    return root


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AICORP_SANDBOX_SECCOMP", raising=False)
    monkeypatch.delenv("AICORP_SANDBOX_RUNTIME", raising=False)


def _values(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def _both(settings: Settings, ws: Path, tmp_path: Path) -> list[list[str]]:
    sb = DockerSandbox("run-H", ws, settings)
    hidden = tmp_path / "hidden"
    hidden.mkdir(exist_ok=True)
    return [sb.start_argv(), sb.oneshot_argv("x1", "true", {"hidden": hidden})]


# ---- argv -----------------------------------------------------------------------------


def test_hardening_flags_on_every_container(settings: Settings, ws: Path, tmp_path: Path) -> None:
    for argv in _both(settings, ws, tmp_path):
        assert _values(argv, "--user") == [SANDBOX_USER]
        assert not SANDBOX_USER.startswith("0")
        assert "--read-only" in argv
        assert _values(argv, "--tmpfs")[0].split(":")[0] == "/tmp"
        assert _values(argv, "--cap-drop") == ["ALL"] and "--cap-add" not in argv
        opts = _values(argv, "--security-opt")
        assert "no-new-privileges" in opts
        assert not any("unconfined" in o for o in opts)
        assert int(_values(argv, "--pids-limit")[0]) <= 256
        assert _values(argv, "--network") == ["none"]
        assert _values(argv, "--memory-swap") == _values(argv, "--memory")
        assert "--privileged" not in argv and "--runtime" not in argv


def test_custom_seccomp_profile(settings: Settings, ws: Path, tmp_path: Path,
                                monkeypatch: pytest.MonkeyPatch) -> None:
    prof = tmp_path / "seccomp.json"
    prof.write_text('{"defaultAction": "SCMP_ACT_ERRNO"}', encoding="utf-8")
    monkeypatch.setenv("AICORP_SANDBOX_SECCOMP", str(prof))
    for argv in _both(settings, ws, tmp_path):
        assert any(o.startswith("seccomp=") and o.endswith("seccomp.json")
                   for o in _values(argv, "--security-opt"))


@pytest.mark.parametrize("bad", ["unconfined", "does-not-exist.json"])
def test_unsafe_or_missing_seccomp_is_refused(settings: Settings, ws: Path, bad: str,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AICORP_SANDBOX_SECCOMP", bad)
    with pytest.raises(AicorpError):
        DockerSandbox("run-H", ws, settings).start_argv()


def test_gvisor_runtime_from_env(settings: Settings, ws: Path, tmp_path: Path,
                                 monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AICORP_SANDBOX_RUNTIME", "runsc")
    for argv in _both(settings, ws, tmp_path):
        assert _values(argv, "--runtime") == ["runsc"]


def test_bad_runtime_name_is_refused(settings: Settings, ws: Path,
                                     monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AICORP_SANDBOX_RUNTIME", "runsc --privileged")
    with pytest.raises(AicorpError):
        DockerSandbox("run-H", ws, settings).start_argv()


def test_dockerfile_runs_as_non_root() -> None:
    text = (Path(__file__).resolve().parents[1] / "docker" / "Dockerfile").read_text("utf-8")
    users = [ln.split()[1] for ln in text.splitlines() if ln.startswith("USER ")]
    assert users and users[-1] not in ("root", "0")
    assert SANDBOX_USER.split(":")[0] in text  # uid in the image matches the --user flag


# ---- against a real daemon --------------------------------------------------------------

docker_only = pytest.mark.skipif(not docker_available(), reason="Docker daemon not available")


@pytest.fixture
def sandbox(settings: Settings) -> Iterator[DockerSandbox]:
    settings.sandbox = "docker"
    ws = settings.workspaces_dir / "hard"
    ws.mkdir(parents=True)
    sb = SandboxManager(settings).for_run(f"hard-{time.time_ns()}", ws)
    assert isinstance(sb, DockerSandbox)
    yield sb
    sb.close()


def _sh(sb: DockerSandbox, cmd: str) -> str:
    res = sb.run(cmd, timeout_s=60, output_cap=20_000)
    return f"exit={res.exit_code}\n{res.output}"


@docker_only
def test_container_identity_and_kernel_hardening(sandbox: DockerSandbox) -> None:
    out = _sh(sandbox, "id -u; id -g; grep -E '^(Seccomp|NoNewPrivs|CapEff|CapBnd):' "
                       "/proc/self/status")
    lines = out.splitlines()
    assert lines[0] == "exit=0", out
    assert lines[1] == "1000" and lines[2] == "1000"
    status = dict(ln.split(":\t") for ln in lines[3:] if ":\t" in ln)
    assert status["Seccomp"].strip() == "2", out  # a seccomp filter is active
    assert status["NoNewPrivs"].strip() == "1"
    assert int(status["CapEff"], 16) == 0 and int(status["CapBnd"], 16) == 0


@docker_only
def test_root_fs_is_read_only_and_tmp_is_writable(sandbox: DockerSandbox) -> None:
    out = _sh(sandbox, "touch /etc/x 2>&1; touch /usr/x 2>&1; echo ok > /tmp/t && cat /tmp/t; "
                       "echo w > /workspace/w.txt && cat /workspace/w.txt")
    assert out.count("Read-only file system") == 2, out
    assert "\nok\n" in out and out.rstrip().endswith("w")


@docker_only
def test_privileged_operations_fail(sandbox: DockerSandbox) -> None:
    out = _sh(sandbox, "su -c true root </dev/null 2>&1 | head -1; "
                       "python -c \"import os; os.setuid(0)\" 2>&1 | tail -1; "
                       "mount -t tmpfs none /mnt 2>&1 | head -1; "
                       "chown root /workspace 2>&1 | head -1")
    assert "PermissionError" in out, out
    assert out.lower().count("permission denied") + out.lower().count("not permitted") \
        + out.lower().count("must be") + out.lower().count("only root") >= 2, out


@docker_only
def test_pids_limit_stops_a_fork_bomb(sandbox: DockerSandbox) -> None:
    res = sandbox.run(
        "python -c \"import os,sys\n"
        "n=0\n"
        "try:\n"
        "    for _ in range(2000):\n"
        "        pid=os.fork()\n"
        "        if pid==0:\n"
        "            import time; time.sleep(30); os._exit(0)\n"
        "        n+=1\n"
        "except OSError as e:\n"
        "    print('blocked', n, e.errno)\n"
        "sys.stdout.flush(); os._exit(0)\"",
        timeout_s=60, output_cap=5000)
    assert "blocked" in res.output, res.output
    assert int(res.output.split("blocked")[1].split()[0]) < 300


@docker_only
def test_no_network_inside(sandbox: DockerSandbox) -> None:
    out = _sh(sandbox, "python -c \"import socket\n"
                       "try:\n    socket.create_connection(('1.1.1.1', 80), timeout=3); print('NET')\n"
                       "except OSError as e:\n    print('nonet', type(e).__name__)\"")
    assert "nonet" in out and "NET\n" not in out, out
