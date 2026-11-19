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

V3 fix (verdict integrity): `run_tests(..., isolated=True)` is what the tester and the eval
hidden suites use. Team files must not be able to replace pytest or hook it:
- `python -m pytest` puts the cwd FIRST on sys.path, so a workspace pytest.py would run
  instead of pytest. An isolated run is `python -I -B -X utf8 <bootstrap> <pytest args>`
  (-I: no cwd / script dir on sys.path, PYTHON* env and user site ignored; -B: no .pyc
  writes; -X utf8 because -I also ignores PYTHONIOENCODING). The bootstrap lives in the
  tools dir next to the empty ini (the read-only "pytest_ini" mount in a sandbox): it drops
  every PYTEST_* variable (PYTEST_ADDOPTS, PYTEST_PLUGINS), disables plugin autoload,
  imports the REAL pytest and only then APPENDS the workspace (cwd) to sys.path, so team
  code is importable but cannot shadow the stdlib or installed packages. Plus
  --disable-plugin-autoload and the --noconftest / -c ini / --rootdir flags above.
- A JUnit XML report is a second, independent signal (IsolatedTestRunResult.verdict_ok:
  exit 0 + pytest summary AND JUnit tests > 0, failures + errors == 0, not all skipped).
  Subprocess sandbox: the report goes to a private host temp dir, read after the run.
  Any other sandbox (docker: the workspace may be mounted read-only, /tmp is a private
  tmpfs): the report goes to /tmp/aicorp-junit-<nonce>.xml and a SEPARATE clean
  interpreter (python -I + the summariser from the tools dir) prints one line
  `AICORP-JUNIT <nonce> tests=.. failures=.. errors=.. skipped=..` after pytest exits.
  Residual risk: team code imported by the tests runs inside the pytest process and could
  still rewrite the report; the cross-check defeats faked exit codes and summary lines,
  not a determined in-process attacker (full isolation = DockerSandbox + V5 hardening).
"""

from __future__ import annotations

import os
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import threading
import xml.etree.ElementTree as ET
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
# Scratch dirs for isolated test runs (holders, JUnit reports, the shared ini). On Windows
# pytest lstat()s every sibling entry of every ancestor directory of its target, so a
# scratch dir created and deleted directly in %TEMP% breaks collection of any workspace
# that also lives under %TEMP% (a false FAILED verdict, "stalled"). build_services points
# this at <home>/tmp, which is never an ancestor of a workspace (V6 review fix).
_SCRATCH_ROOT: Path | None = None


def set_scratch_root(path: Path | None) -> None:
    global _SCRATCH_ROOT
    if path is not None:
        Path(path).mkdir(parents=True, exist_ok=True)
    _SCRATCH_ROOT = Path(path) if path is not None else None


def scratch_mkdtemp(prefix: str) -> str:
    """tempfile.mkdtemp under the scratch root (or the system temp dir when unset)."""
    root = _SCRATCH_ROOT
    if root is not None:
        root.mkdir(parents=True, exist_ok=True)
        return tempfile.mkdtemp(prefix=prefix, dir=str(root))
    return tempfile.mkdtemp(prefix=prefix)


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


@dataclass(frozen=True)
class IsolatedTestRunResult(TestRunResult):
    """TestRunResult plus the JUnit XML counts (run_tests(..., isolated=True)). The exit
    code and the JUnit report must agree: use .verdict_ok."""

    __test__ = False

    junit_found: bool = False
    junit_tests: int = 0
    junit_failures: int = 0
    junit_errors: int = 0
    junit_skipped: int = 0

    @property
    def junit_ok(self) -> bool:
        return (self.junit_found and self.junit_tests > 0 and self.junit_failures == 0
                and self.junit_errors == 0 and self.junit_tests > self.junit_skipped)

    @property
    def disagree(self) -> bool:
        """Exit code and JUnit report tell different stories (a sign of tampering)."""
        return (self.exit_code == 0) != self.junit_ok

    @property
    def verdict_ok(self) -> bool:
        """exit 0 + a pytest summary with >= 1 pass AND JUnit tests > 0, no failures or
        errors. When exit code and JUnit disagree, this is False."""
        return self.ok and self.junit_ok and not self.disagree

    def counts_line(self) -> str:
        junit = (f"junit: {self.junit_tests} tests, {self.junit_failures} failures, "
                 f"{self.junit_errors} errors" if self.junit_found else "junit: no report")
        return f"{super().counts_line()}; {junit}"


JunitCounts = tuple[int, int, int, int]  # tests, failures, errors, skipped


def parse_junit_counts(path: Path) -> JunitCounts | None:
    """(tests, failures, errors, skipped) summed over every <testsuite> in a JUnit XML
    file, or None when it is missing or not JUnit XML."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    if not suites:
        return None
    try:
        t, f, e, s = (sum(int(x.get(k, "0")) for x in suites)
                      for k in ("tests", "failures", "errors", "skipped"))
    except ValueError:
        return None
    return t, f, e, s


JUNIT_MARK = "AICORP-JUNIT"


def parse_junit_summary_line(output: str, nonce: str) -> JunitCounts | None:
    """Counts from the LAST summariser line carrying this run's nonce, else None."""
    pat = re.compile(rf"^{JUNIT_MARK} {re.escape(nonce)} tests=(\d+) failures=(\d+) "
                     r"errors=(\d+) skipped=(\d+)[ \t]*$", re.MULTILINE)
    found = pat.findall(output)
    if not found:
        return None
    t, f, e, s = (int(g) for g in found[-1])
    return t, f, e, s


BOOTSTRAP_NAME = "aicorp_pytest.py"
JUNIT_SUMMARY_NAME = "aicorp_junit.py"
SAFE_PYTHON = "python -I -B -X utf8"

_BOOTSTRAP_SRC = '''"""aicorp tester bootstrap (generated). Runs the REAL pytest; the workspace (cwd)
is APPENDED to sys.path only after pytest is imported, so team modules cannot shadow
pytest, its plugins or the stdlib."""
import os
import sys

for _k in [k for k in os.environ if k.upper().startswith("PYTEST_")]:
    del os.environ[_k]
os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
import pytest  # noqa: E402

sys.path.append(os.getcwd())
sys.exit(int(pytest.main(sys.argv[1:])))
'''

_SUMMARY_SRC = '''"""aicorp JUnit summariser (generated). Runs in a clean interpreter after pytest."""
import sys
import xml.etree.ElementTree as ET

path, nonce = sys.argv[1], sys.argv[2]
try:
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    if not suites:
        raise ValueError("no testsuite")
    n = [sum(int(s.get(k, "0")) for s in suites)
         for k in ("tests", "failures", "errors", "skipped")]
except Exception:
    print("\\nAICORP-JUNIT " + nonce + " missing")
else:
    print("\\nAICORP-JUNIT %s tests=%d failures=%d errors=%d skipped=%d" % (nonce, *n))
'''

_TOOL_FILES = {"pytest.ini": "[pytest]\n", BOOTSTRAP_NAME: _BOOTSTRAP_SRC,
               JUNIT_SUMMARY_NAME: _SUMMARY_SRC}


def isolated_ini() -> Path:
    """An empty pytest.ini in a private temp dir (outside every workspace), created once.
    The same dir holds the isolated-run bootstrap and the JUnit summariser; each call
    rewrites any of the three files whose content changed (cheap tamper repair: in
    subprocess mode team commands can write anywhere on the host)."""
    global _INI_PATH
    with _INI_LOCK:
        if _INI_PATH is None or not _INI_PATH.is_file():
            _INI_PATH = Path(scratch_mkdtemp("aicorp-pytest-")) / "pytest.ini"
        for name, content in _TOOL_FILES.items():
            f = _INI_PATH.parent / name
            try:
                same = f.read_text(encoding="utf-8") == content
            except OSError:
                same = False
            if not same:
                f.write_text(content, encoding="utf-8", newline="\n")
        return _INI_PATH


_PYTEST_PREFIX = re.compile(
    r"^\s*(?:(?:python3?|py)\s+-m\s+pytest|pytest|py\.test)(?=\s|$)")


def isolate_pytest_command(test_command: str, bootstrap: str) -> str:
    """Replace a leading `python -m pytest` / `pytest` with the safe interpreter and the
    bootstrap. Other commands come back unchanged (they still need a JUnit report)."""
    m = _PYTEST_PREFIX.match(test_command)
    if m is None:
        return test_command.strip()
    return f"{SAFE_PYTHON} {_quote(bootstrap)}{test_command[m.end():]}".strip()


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
    extra_flags: list[str] | None = None,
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
    flags += list(extra_flags or [])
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
    isolated: bool = False,
    import_mode: str | None = None,
) -> TestRunResult:
    """V3: pass `sandbox` (workspace.sandbox.Sandbox) to run inside the run's sandbox;
    None keeps the plain subprocess runner (unit tests).

    With a sandbox, the empty pytest ini travels as the read-only mount "pytest_ini" (plus
    the caller's ro_mounts), and mounted_target names one of the caller's ro_mounts whose
    directory is run as an extra test target, by path sandbox.mount_path(name).

    isolated=True (the tester, eval hidden suites; see the module docstring): safe
    interpreter + bootstrap, plugin autoload off, a JUnit report cross-check; returns an
    IsolatedTestRunResult (use .verdict_ok). Without a sandbox it runs in a
    SubprocessSandbox of the workspace. import_mode (e.g. "importlib") is passed to
    pytest as --import-mode for suites whose files must not touch sys.path."""
    if isolated:
        if sandbox is None:
            from aicorp.workspace.sandbox import SubprocessSandbox

            sandbox = SubprocessSandbox(Path(ws.root))
        return _run_isolated(ws, test_command, target, sandbox=sandbox, timeout_s=timeout_s,
                             output_cap=output_cap, should_stop=should_stop,
                             ro_mounts=ro_mounts, mounted_target=mounted_target,
                             import_mode=import_mode)
    basetemp, holder = _private_basetemp(sandbox)
    try:
        res = _run_plain(ws, test_command, target, sandbox=sandbox, timeout_s=timeout_s,
                         output_cap=output_cap, should_stop=should_stop, ro_mounts=ro_mounts,
                         mounted_target=mounted_target, basetemp=basetemp)
    finally:
        if holder is not None:
            shutil.rmtree(holder, ignore_errors=True)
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


def _run_plain(ws: Workspace, test_command: str, target: str, *, sandbox: Any,
               timeout_s: float, output_cap: int, should_stop: Callable[[], bool] | None,
               ro_mounts: dict[str, Path] | None, mounted_target: str,
               basetemp: str) -> Any:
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
                                 mounted_target=extra, extra_flags=[basetemp])
        return sandbox.run(cmd, timeout_s=timeout_s, output_cap=output_cap,
                           should_stop=should_stop, ro_mounts=mounts)
    if mounted_target:
        raise ValueError("mounted_target needs a sandbox")
    cmd = build_test_command(ws, test_command, target, extra_flags=[basetemp])
    return run_command(cmd, Path(ws.root), timeout_s, output_cap, should_stop=should_stop)


_IMPORT_MODES = ("prepend", "append", "importlib")


def _private_basetemp(sandbox: Any) -> tuple[str, Path | None]:
    """A --basetemp for one pytest run, so it never shares (or prunes) the machine-wide
    %TEMP%/pytest-of-<user> dirs with other pytest processes (a race that made collection
    fail with a stat error under load). Host runs: a fresh private dir (returned for
    cleanup); container runs: a unique path under the container's /tmp."""
    if sandbox is None or getattr(sandbox, "kind", "") == "subprocess":
        holder = Path(scratch_mkdtemp("aicorp-pt-"))
        return f"--basetemp={_quote(str(holder / 't'))}", holder
    return f"--basetemp=/tmp/aicorp-pt-{secrets.token_hex(8)}", None


def _run_isolated(ws: Workspace, test_command: str, target: str, *, sandbox: Any,
                  timeout_s: float, output_cap: int,
                  should_stop: Callable[[], bool] | None,
                  ro_mounts: dict[str, Path] | None, mounted_target: str,
                  import_mode: str | None) -> IsolatedTestRunResult:
    ini = isolated_ini()
    tools = ini.parent
    mounts = {**(ro_mounts or {}), INI_MOUNT: tools}
    tools_path = sandbox_mount_path(sandbox, INI_MOUNT, tools)
    extra = ""
    if mounted_target:
        if mounted_target not in mounts or mounted_target == INI_MOUNT:
            raise ValueError(f"mounted_target {mounted_target!r} is not a caller ro_mount")
        extra = sandbox_mount_path(sandbox, mounted_target, mounts[mounted_target])
    nonce = secrets.token_hex(12)
    on_host = getattr(sandbox, "kind", "") == "subprocess"
    report_dir: Path | None = None
    if on_host:
        report_dir = Path(scratch_mkdtemp("aicorp-junit-"))
        junit = str(report_dir / f"{nonce}.xml")
    else:
        junit = f"/tmp/aicorp-junit-{nonce}.xml"
    basetemp, bt_holder = _private_basetemp(sandbox)
    flags = ["--disable-plugin-autoload", f"--junitxml={_quote(junit)}", basetemp]
    if import_mode:
        if import_mode not in _IMPORT_MODES:
            raise ValueError(f"invalid import_mode {import_mode!r}")
        flags.append(f"--import-mode={import_mode}")
    base = isolate_pytest_command(test_command, join_mount(tools_path, BOOTSTRAP_NAME))
    cmd = build_test_command(ws, base, target, ini=join_mount(tools_path, ini.name),
                             rootdir=".", mounted_target=extra, extra_flags=flags)
    if not on_host:
        # POSIX sh inside the container: keep pytest's exit code, then summarise the
        # report in a clean interpreter that never imports team code.
        summary = join_mount(tools_path, JUNIT_SUMMARY_NAME)
        cmd = (f"{cmd}; aicorp_rc=$?; {SAFE_PYTHON} {_quote(summary)} {_quote(junit)} "
               f"{nonce}; exit $aicorp_rc")
    try:
        res = sandbox.run(cmd, timeout_s=timeout_s, output_cap=output_cap,
                          should_stop=should_stop, ro_mounts=mounts)
        if report_dir is not None:
            jc = parse_junit_counts(report_dir / f"{nonce}.xml")
        else:
            jc = parse_junit_summary_line(res.output, nonce)
    finally:
        if report_dir is not None:
            shutil.rmtree(report_dir, ignore_errors=True)
        if bt_holder is not None:
            shutil.rmtree(bt_holder, ignore_errors=True)
    output = re.sub(rf"\n?^{JUNIT_MARK} {nonce} .*$", "", res.output, flags=re.MULTILINE)
    stopped = res.timed_out or res.killed
    counts = parse_pytest_summary(output) if not stopped else None
    c = counts or {}
    j = (jc if jc is not None and not stopped else None)
    return IsolatedTestRunResult(
        exit_code=res.exit_code, output=output, timed_out=res.timed_out, killed=res.killed,
        passed=c.get("passed", 0), failed=c.get("failed", 0), errors=c.get("errors", 0),
        skipped=c.get("skipped", 0), summary_found=counts is not None,
        junit_found=j is not None,
        junit_tests=j[0] if j else 0, junit_failures=j[1] if j else 0,
        junit_errors=j[2] if j else 0, junit_skipped=j[3] if j else 0,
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

    # V7: the caller's own sandbox (one shared sandbox when per-agent sandboxes are off)
    return sandbox_for(ctx.services, ctx.run_id, ctx.agent.id)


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
