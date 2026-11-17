"""V3 S4: DockerSandbox against a real daemon and the aicorp-sandbox image. Skipped when
`docker info` does not answer. Build the image first: docker build -t aicorp-sandbox:py313
docker/ (see docker/README.md)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from aicorp.config import Settings
from aicorp.tools.shell import ShellResult
from aicorp.workspace.sandbox import DockerSandbox, SandboxManager, docker_available

pytestmark = pytest.mark.skipif(not docker_available(),
                                reason="Docker daemon not available")


@pytest.fixture
def sandbox(settings: Settings) -> Iterator[DockerSandbox]:
    settings.sandbox = "docker"
    ws = settings.workspaces_dir / "itest"
    ws.mkdir(parents=True)
    settings.db_path.write_text("governance db", encoding="utf-8")
    (settings.tester_dir / "itest" / "hidden").mkdir(parents=True)
    (settings.tester_dir / "itest" / "hidden" / "test_hidden.py").write_text(
        "def test_hidden():\n    assert True\n", encoding="utf-8")
    sb = SandboxManager(settings).for_run(f"itest-{time.time_ns()}", ws)
    assert isinstance(sb, DockerSandbox)
    yield sb
    sb.close()


def _run(sb: DockerSandbox, cmd: str, *, timeout_s: float = 60,
         should_stop: Callable[[], bool] | None = None,
         ro_mounts: dict[str, Path] | None = None) -> ShellResult:
    return sb.run(cmd, timeout_s=timeout_s, output_cap=20_000, should_stop=should_stop,
                  ro_mounts=ro_mounts)


def test_workspace_writes_are_visible_on_host(sandbox: DockerSandbox) -> None:
    res = _run(sandbox, "python -c \"open('out.txt','w').write('hi')\" && whoami && pwd")
    assert res.exit_code == 0, res.output
    assert "/workspace" in res.output and "root" not in res.output.split()
    assert (sandbox.root / "out.txt").read_text() == "hi"


def test_host_db_and_tester_dir_are_invisible(sandbox: DockerSandbox,
                                              settings: Settings) -> None:
    res = _run(sandbox, f"ls {settings.home.as_posix()} 2>&1; ls /mnt 2>&1; "
                        "find / -name 'aicorp.sqlite' -o -name test_hidden.py 2>/dev/null")
    assert "aicorp.sqlite" not in res.output and "test_hidden.py" not in res.output


def test_no_network_and_no_host_env(sandbox: DockerSandbox,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-integration-secret-123456789")
    res = _run(sandbox, "env; python -c \"import socket; "
                        "socket.create_connection(('1.1.1.1', 53), timeout=3)\"")
    assert res.exit_code != 0
    assert "integration-secret" not in res.output and "OPENAI" not in res.output


def test_read_only_root_and_pytest_works(sandbox: DockerSandbox) -> None:
    assert _run(sandbox, "touch /etc/x").exit_code != 0
    (sandbox.root / "test_a.py").write_text("def test_a():\n    assert 1\n")
    res = _run(sandbox, "python -m pytest -q -p no:cacheprovider")
    assert res.exit_code == 0 and "1 passed" in res.output, res.output


def test_ro_mount_is_read_only(sandbox: DockerSandbox, settings: Settings) -> None:
    hidden = settings.tester_dir / "itest" / "hidden"
    res = _run(sandbox, "python -m pytest -q -p no:cacheprovider /mnt/hidden "
                        "&& touch /mnt/hidden/x", ro_mounts={"hidden": hidden})
    assert "1 passed" in res.output and res.exit_code != 0
    assert not (hidden / "x").exists()


def test_ro_mount_command_cannot_write_workspace_but_can_write_tmp(
        sandbox: DockerSandbox, settings: Settings) -> None:
    """V3 fix: hidden tests cannot be exfiltrated. A command that gets ro_mounts (the
    tester's hidden suite) sees the workspace read-only, so team code imported by a hidden
    test cannot copy /mnt/hidden into it; /tmp and HOME stay writable."""
    hidden = settings.tester_dir / "itest" / "hidden"
    res = _run(sandbox, "touch /workspace/planted; echo touch=$?; "
                        "cp /mnt/hidden/test_hidden.py /workspace/stolen.py; echo cp=$?; "
                        "mkdir -p /workspace/sub; echo mkdir=$?; "
                        "echo ok > /tmp/scratch && cat /tmp/scratch; "
                        "touch \"$HOME/.rc\" && echo home=ok",
               ro_mounts={"hidden": hidden})
    out = res.output
    assert "touch=0" not in out and "cp=0" not in out and "mkdir=0" not in out, out
    assert "ok" in out.splitlines() and "home=ok" in out, out
    assert not (sandbox.root / "planted").exists()
    assert not (sandbox.root / "stolen.py").exists()
    assert not (sandbox.root / "sub").exists()
    # Commands without ro_mounts are unchanged: the workspace is still writable there.
    assert _run(sandbox, "touch /workspace/fine").exit_code == 0
    assert (sandbox.root / "fine").exists()


def test_kill_switch_ends_background_processes(sandbox: DockerSandbox) -> None:
    stop = threading.Event()
    threading.Timer(2.0, stop.set).start()
    res = _run(sandbox, "(sleep 300 &) ; sleep 300", should_stop=stop.is_set)
    assert res.killed
    # the container was killed and is recreated fresh: no leftover sleep
    after = _run(sandbox, "for f in /proc/[0-9]*/cmdline; do tr '\\0' ' ' < $f; echo; done "
                          "| grep -c 'sleep 30[0]'")
    assert after.output.strip().splitlines()[0] == "0", after.output


def test_timeout(sandbox: DockerSandbox) -> None:
    res = _run(sandbox, "sleep 30", timeout_s=2)
    assert res.timed_out and res.exit_code == -1
    assert _run(sandbox, "echo back").output.strip() == "back"
