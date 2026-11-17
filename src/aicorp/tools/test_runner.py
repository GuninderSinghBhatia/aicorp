"""Test runner (run_tests tool, and the tester's deterministic check). Part C 2.6, 2.9.

Runs the approved proposal's test_command (plus an optional target) in the workspace and
returns the REAL exit code, the output tail and the parsed pytest summary. Uses
tools/shell.run_command, so the same caveat applies: not a security boundary in V1.

Team code must not be able to fake a green run, so pytest always gets:
  --noconftest            workspace conftest.py files are never loaded
  -p no:cacheprovider     no .pytest_cache in the workspace
  -c <empty pytest.ini>   an empty ini OUTSIDE the workspace, so workspace pytest.ini /
                          pyproject / setup.cfg / tox.ini (addopts, plugins) are ignored.
                          With a sandbox the ini's directory is passed as the read-only
                          mount "pytest_ini", so the same flag works inside a container.
  --rootdir <workspace>   node ids stay workspace-relative ("." with a sandbox, whose
                          commands start in the workspace root)
and a run only counts as passed when exit_code == 0 AND the pytest summary line is
present AND it reports at least one passed test (TestRunResult.ok).
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from aicorp.errors import ToolDenied
from aicorp.redact import redact
from aicorp.tools.base import ToolContext, ToolSpec
from aicorp.tools.shell import (
    ShellResult,
    format_result,
    kill_probe,
    record_changes,
    run_command,
    snapshot_files,
)
from aicorp.workspace.manager import Workspace

# A target is a workspace path or pytest node id: no spaces or shell metacharacters, so
# callers without run_shell (the tester) cannot smuggle extra commands into the shell.
_TARGET_RE = re.compile(r"^(?!-)[A-Za-z0-9_./\\\-]+(::[A-Za-z0-9_.\-\[\]]+)*$")

# Pytest's final summary, e.g. "1 failed, 2 passed in 0.12s" or "== 3 passed in 1.0s ==".
_SUMMARY_RE = re.compile(
    r"^[=\s]*((?:\d+ [a-z]+(?:, )?)+|no tests ran) in \d+(?:\.\d+)?s\b.*$", re.MULTILINE
)
_COUNT_RE = re.compile(r"(\d+) ([a-z]+)")
_COUNT_KEYS = {
    "passed": "passed", "failed": "failed", "error": "errors", "errors": "errors",
    "skipped": "skipped", "xfailed": "xfailed", "xpassed": "xpassed",
}

_INI_LOCK = threading.Lock()
_INI_PATH: Path | None = None


@dataclass(frozen=True)
class TestRunResult(ShellResult):
    """ShellResult plus the parsed pytest summary."""

    __test__ = False  # not a pytest test class

    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    summary_found: bool = False  # the pytest summary line ("N passed in Xs") was seen

    @property
    def ok(self) -> bool:
        """The deterministic check: real exit 0, a pytest summary, at least one pass."""
        return self.exit_code == 0 and self.summary_found and self.passed > 0

    def counts_line(self) -> str:
        if not self.summary_found:
            return "tests: no pytest summary line found"
        return (f"tests: {self.passed} passed, {self.failed} failed, {self.errors} errors, "
                f"{self.skipped} skipped")


def parse_pytest_summary(output: str) -> dict[str, int] | None:
    """Counts from the LAST pytest summary line in output, or None if there is none."""
    matches = list(_SUMMARY_RE.finditer(output))
    if not matches:
        return None
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0, "xfailed": 0, "xpassed": 0}
    for n, word in _COUNT_RE.findall(matches[-1].group(1)):
        key = _COUNT_KEYS.get(word)
        if key:
            counts[key] += int(n)
    return counts


def isolated_ini() -> Path:
    """An empty pytest.ini in a private temp dir (outside every workspace), created once."""
    global _INI_PATH
    with _INI_LOCK:
        if _INI_PATH is None or not _INI_PATH.is_file():
            ini = Path(tempfile.mkdtemp(prefix="aicorp-pytest-")) / "pytest.ini"
            ini.write_text("[pytest]\n", encoding="utf-8")
            _INI_PATH = ini
        return _INI_PATH


def _quote(arg: str) -> str:
    return subprocess.list2cmdline([arg]) if os.name == "nt" else shlex.quote(arg)


def validate_target(ws: Workspace, target: str) -> str:
    """Return the target normalised to a workspace-relative POSIX path (+ node id)."""
    target = target.strip()
    if not target:
        return ""
    if not _TARGET_RE.match(target):
        raise ToolDenied(
            f"invalid test target {target!r}: use a workspace path or pytest node id "
            "like tests/test_app.py::test_add"
        )
    path, sep, node = target.partition("::")
    rel = ws.relpath(path)
    if rel.startswith("-") or rel == ".":
        raise ToolDenied(f"invalid test target {target!r}")
    return rel + (sep + node if sep else "")


def build_test_command(
    ws: Workspace,
    test_command: str,
    target: str = "",
    *,
    ini: str | None = None,
    rootdir: str | None = None,
    mounted_target: str = "",
) -> str:
    """test_command + the isolation flags + the validated target.

    ini / rootdir replace the host paths (sandboxed runs). mounted_target is a path outside
    the workspace chosen by the CALLER (the tester's read-only hidden-test mount); it is
    quoted, not validated against the workspace."""
    cmd = test_command.strip()
    flags = ["--noconftest"]
    if "no:cacheprovider" not in cmd:
        flags += ["-p", "no:cacheprovider"]
    flags += ["-c", _quote(ini or str(isolated_ini())),
              "--rootdir", _quote(rootdir or str(Path(ws.root).resolve()))]
    cmd = f"{cmd} {' '.join(flags)}"
    tgt = validate_target(ws, target)
    if tgt:
        cmd = f"{cmd} {tgt}"
    if mounted_target:
        cmd = f"{cmd} {_quote(mounted_target)}"
    return cmd


INI_MOUNT = "pytest_ini"


def sandbox_mount_path(sandbox: Any, name: str, host_dir: Path) -> str:
    """Where ro_mount `name` (host_dir) appears to the commands of `sandbox`.

    SubprocessSandbox only learns a mount when a command runs with it, so before that its
    mount_path raises KeyError: a subprocess mount is the host directory itself, a docker
    mount is /mnt/<name> (Sandbox.mount_path contract)."""
    try:
        return str(sandbox.mount_path(name))
    except KeyError:
        if getattr(sandbox, "kind", "") == "subprocess":
            return str(host_dir)
        return f"/mnt/{name}"


def join_mount(base: str, *parts: str) -> str:
    """Join with "/": valid on the host (Windows included) and inside a Linux container."""
    return "/".join([base.rstrip("/\\"), *parts])


def run_tests(
    ws: Workspace,
    test_command: str,
    target: str,
    *,
    timeout_s: float,
    output_cap: int,
    should_stop: Callable[[], bool] | None = None,
    sandbox: Any = None,
    ro_mounts: dict[str, Path] | None = None,
    mounted_target: str = "",
) -> TestRunResult:
    """V3: pass `sandbox` (workspace.sandbox.Sandbox) to run inside the run's sandbox;
    None keeps the plain subprocess runner (unit tests, eval hidden suites).

    With a sandbox, the empty pytest ini travels as the read-only mount "pytest_ini" (plus
    the caller's ro_mounts), and mounted_target names one of the caller's ro_mounts whose
    directory is run as an extra test target, by path sandbox.mount_path(name)."""
    if sandbox is not None:
        ini = isolated_ini()
        mounts = {**(ro_mounts or {}), INI_MOUNT: ini.parent}
        ini_path = join_mount(sandbox_mount_path(sandbox, INI_MOUNT, ini.parent), ini.name)
        extra = ""
        if mounted_target:
            if mounted_target not in mounts or mounted_target == INI_MOUNT:
                raise ValueError(f"mounted_target {mounted_target!r} is not a caller ro_mount")
            extra = sandbox_mount_path(sandbox, mounted_target, mounts[mounted_target])
        cmd = build_test_command(ws, test_command, target, ini=ini_path, rootdir=".",
                                 mounted_target=extra)
        res = sandbox.run(cmd, timeout_s=timeout_s, output_cap=output_cap,
                          should_stop=should_stop, ro_mounts=mounts)
    else:
        if mounted_target:
            raise ValueError("mounted_target needs a sandbox")
        cmd = build_test_command(ws, test_command, target)
        res = run_command(cmd, Path(ws.root), timeout_s, output_cap, should_stop=should_stop)
    counts = parse_pytest_summary(res.output) if not (res.timed_out or res.killed) else None
    c = counts or {}
    return TestRunResult(
        exit_code=res.exit_code,
        output=res.output,
        timed_out=res.timed_out,
        killed=res.killed,
        passed=c.get("passed", 0),
        failed=c.get("failed", 0),
        errors=c.get("errors", 0),
        skipped=c.get("skipped", 0),
        summary_found=counts is not None,
    )


def format_test_result(result: TestRunResult) -> str:
    return (f"{format_result(result)}\n{result.counts_line()}\n"
            f"tests_ok={'yes' if result.ok else 'no'}")


# ---- run_tests tool -----------------------------------------------------------------


class RunTestsArgs(BaseModel):
    target: str = Field(
        default="",
        description="Optional test file or pytest node id; empty runs the whole suite.",
    )


def _sandbox(ctx: ToolContext) -> Any:
    from aicorp.workspace.sandbox import sandbox_for

    return sandbox_for(ctx.services, ctx.run_id)


def _run_tests(ctx: ToolContext, args: RunTestsArgs) -> str:
    services = ctx.services
    run = services.store.get_run(ctx.run_id)
    if run.approved_proposal is None:
        raise ToolDenied("no approved test command yet (the org is not approved)")
    ws = services.workspaces.get(ctx.run_id)
    validate_target(ws, args.target)  # deny a bad target before anything runs
    before = snapshot_files(ws.root, ws.list_files())
    result = run_tests(
        ws,
        run.approved_proposal.test_command,
        args.target,
        timeout_s=services.settings.shell_timeout_s,
        output_cap=services.settings.shell_output_cap_chars,
        should_stop=kill_probe(ctx),
        sandbox=_sandbox(ctx),
    )
    note = record_changes(ctx, before, snapshot_files(ws.root, ws.list_files()))
    return redact(format_test_result(result) + note)


RUN_TESTS = ToolSpec(
    name="run_tests",
    description=(
        "Run the approved test command in the workspace (optionally on one target). "
        "Returns exit_code=N, the output tail and the parsed pytest counts; the tests pass "
        "only when exit_code=0 and at least one test passed (tests_ok=yes). conftest.py "
        "and workspace pytest config are ignored: put fixtures in the test modules."
    ),
    args_model=RunTestsArgs,
    handler=_run_tests,
)
