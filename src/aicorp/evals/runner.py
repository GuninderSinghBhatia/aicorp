"""Eval runner. V2 stream S5 Evals implements. Part C 2.17.

Tasks live in evals/tasks/<name>.yaml at the repo root: prompt, budget_usd, hidden test
files (path -> content) and an optional `fake_script` for offline runs.
"""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING

from ulid import ULID

from aicorp.models.evals import EvalResult
from aicorp.models.events import EventType
from aicorp.models.org import OWNER, SYSTEM, new_id
from aicorp.tools.test_runner import TestRunResult

if TYPE_CHECKING:
    from aicorp.config import Settings
    from aicorp.evals.tasks import EvalTask
    from aicorp.services import Services

_log = logging.getLogger(__name__)

HIDDEN_TEST_COMMAND = "python -m pytest -q -p no:cacheprovider"
HIDDEN_DIR_PREFIX = "_hidden_tests_"
JUNIT_NAME = "hidden-junit.xml"


@dataclass(frozen=True)
class HiddenSuiteResult(TestRunResult):
    """TestRunResult plus the JUnit XML counts. The solution module is imported into the
    same pytest process as the hidden tests, so it could patch pytest's exit code or its
    summary line. The JUnit report is written to a private temp dir OUTSIDE the workspace
    and is a second, independent signal: the hidden suite only passes when both agree.
    Not full isolation (that is the V3 Docker sandbox); see evals/README.md."""

    junit_found: bool = False
    junit_tests: int = 0
    junit_failures: int = 0
    junit_errors: int = 0

    @property
    def junit_ok(self) -> bool:
        return (self.junit_found and self.junit_tests > 0 and self.junit_failures == 0
                and self.junit_errors == 0)

    @property
    def disagree(self) -> bool:
        """Exit code and JUnit report tell different stories (a sign of tampering)."""
        return (self.exit_code == 0) != self.junit_ok

    @property
    def verdict_ok(self) -> bool:
        """Passed: JUnit tests>0, failures=0, errors=0 AND exit 0 AND the summary check.
        When exit code and JUnit disagree, this is False."""
        return self.ok and self.junit_ok and not self.disagree

    def counts_line(self) -> str:
        junit = (f"junit: {self.junit_tests} tests, {self.junit_failures} failures, "
                 f"{self.junit_errors} errors" if self.junit_found else "junit: no report")
        return f"{super().counts_line()}; {junit}"


def parse_junit(path: Path) -> tuple[int, int, int] | None:
    """(tests, failures, errors) summed over every <testsuite> in a JUnit XML file, or
    None when the file is missing or not valid JUnit XML."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    if not suites:
        return None
    try:
        return (sum(int(s.get("tests", "0")) for s in suites),
                sum(int(s.get("failures", "0")) for s in suites),
                sum(int(s.get("errors", "0")) for s in suites))
    except ValueError:
        return None


def _quote(arg: str) -> str:
    return subprocess.list2cmdline([arg]) if os.name == "nt" else shlex.quote(arg)


def run_evals(settings: "Settings", *, tasks_dir: Path, names: list[str] | None = None,
              fake: bool = False) -> list[EvalResult]:
    """For each task: start a run (auto-approve), copy the hidden tests into the workspace
    AFTER the run ends (builders never see them), run them for a REAL exit code, compute
    metrics from the event log, store an EvalResult per task (store.record_eval_result)."""
    from aicorp.evals.tasks import task_paths

    paths = task_paths(Path(tasks_dir), names)
    settings = settings.model_copy(deep=True)
    # Evals are unattended: no owner to sit in a meeting, so meetings are off (V3).
    settings.meeting_triggers = []
    if fake:
        from aicorp.config import FAKE_MODEL

        for role in list(settings.role_models):
            settings.role_models[role] = FAKE_MODEL
    settings.ensure_dirs()
    eval_run_id = new_id()
    commit = git_commit()
    return [_run_one(settings, p, eval_run_id=eval_run_id, commit=commit, fake=fake)
            for p in paths]


def _run_one(settings: "Settings", path: Path, *, eval_run_id: str, commit: str | None,
             fake: bool) -> EvalResult:
    from aicorp.evals.tasks import build_fake_llm, load_task
    from aicorp.runtime.company import Company
    from aicorp.runtime.fake_llm import FakeLLM
    from aicorp.services import build_services

    run_id: str | None = None
    services: Services | None = None
    started = time.monotonic()
    try:
        task = load_task(path)
        services = build_services(settings, llm=build_fake_llm(task) if fake else None)
        company = Company(services)
        try:
            report = company.start(task.prompt, budget_usd=task.budget_usd)
            run_id = report.run_id
            if report.awaiting_approval:
                report = company.approve(run_id)
        finally:
            company.close()
        wall_s = time.monotonic() - started
        hidden = run_hidden_tests(services, run_id, task)
        result = EvalResult(
            eval_run_id=eval_run_id, task=task.name, run_id=run_id, git_commit=commit,
            passed=report.status == "finished" and hidden.verdict_ok,
            hidden_exit=hidden.exit_code, status=report.status, wall_s=round(wall_s, 3),
            **run_metrics(services, run_id),
        )
    except Exception as exc:  # noqa: BLE001 - one broken task must not stop the others
        _log.warning("eval task %s errored: %s: %s", path.stem, type(exc).__name__, exc,
                     exc_info=True)
        metrics: dict[str, float | int] = {}
        if services is not None and run_id is not None:
            try:
                metrics = run_metrics(services, run_id)
            except Exception:  # noqa: BLE001
                metrics = {}
        result = EvalResult(
            eval_run_id=eval_run_id, task=path.stem, run_id=run_id, git_commit=commit,
            passed=False, status="error", wall_s=round(time.monotonic() - started, 3),
            **metrics,
        )
    if services is None:  # e.g. the YAML did not parse: still record the error
        services = build_services(settings, llm=FakeLLM())
    services.store.record_eval_result(result)
    return result


def run_hidden_tests(services: "Services", run_id: str, task: "EvalTask") -> HiddenSuiteResult:
    """Copy the hidden tests into a fresh workspace directory, run them with the hardened
    test runner (real exit code), delete them, and log one tool.call event."""
    ws = services.workspaces.get(run_id)
    dirname = f"{HIDDEN_DIR_PREFIX}{str(ULID()).lower()}"
    result = run_hidden_suite(Path(ws.root), task.hidden_tests, dirname=dirname,
                              timeout_s=services.settings.shell_timeout_s,
                              output_cap=services.settings.shell_output_cap_chars)
    services.store.events.emit(
        run_id, EventType.EVAL_HIDDEN_TESTS, SYSTEM,
        payload={"tool": "eval_hidden_tests", "task": task.name, "ok": result.verdict_ok,
                 "exit_code": result.exit_code, "junit_ok": result.junit_ok,
                 "disagree": result.disagree, "files": sorted(task.hidden_tests),
                 "dir": dirname, "counts": result.counts_line(), "agent_name": "evals"},
    )
    return result


def run_hidden_suite(root: Path, hidden_tests: dict[str, str], *, dirname: str,
                     timeout_s: float = 60, output_cap: int = 20_000) -> HiddenSuiteResult:
    """Write hidden_tests under root/dirname, run them with the hardened runner plus
    `--junitxml=<private temp dir outside the workspace>`, and always remove both
    directories. The solution is imported from root (`python -m pytest` puts the working
    directory on sys.path). Use `.verdict_ok`: exit code, summary line and JUnit report
    must all say green."""
    from aicorp.tools.test_runner import run_tests
    from aicorp.workspace.manager import Workspace

    target = root / dirname
    if target.exists():
        raise FileExistsError(f"hidden test dir already exists: {target}")
    report_dir = Path(tempfile.mkdtemp(prefix="aicorp-junit-"))
    junit = report_dir / JUNIT_NAME
    try:
        for rel, content in hidden_tests.items():
            dest = target / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        cmd = f"{HIDDEN_TEST_COMMAND} --junitxml={_quote(str(junit))}"
        res = run_tests(Workspace(root.name, root), cmd, dirname,
                        timeout_s=timeout_s, output_cap=output_cap)
        counts = parse_junit(junit)
        base = {f.name: getattr(res, f.name) for f in fields(TestRunResult)}
        if counts is None:
            return HiddenSuiteResult(**base)
        tests, failures, errors = counts
        return HiddenSuiteResult(**base, junit_found=True, junit_tests=tests,
                                 junit_failures=failures, junit_errors=errors)
    finally:
        shutil.rmtree(target, ignore_errors=True)
        shutil.rmtree(report_dir, ignore_errors=True)


def run_metrics(services: "Services", run_id: str) -> dict[str, float | int]:
    """usd from the ledger; tokens from llm.call events; sub-hires = agent.hired after the
    owner's kickoff memo (the initial org is created before it); memos sent by agents;
    tester retries = attempts - 1."""
    events = services.store.events.query(run_id)
    llm_calls = [e for e in events if e.type == EventType.LLM_CALL]
    kickoff = next((e.seq for e in events
                    if e.type == EventType.MEMO_SENT and e.actor_id == OWNER), None)
    hires = 0 if kickoff is None else sum(
        1 for e in events if e.type == EventType.AGENT_HIRED and (e.seq or 0) > kickoff)
    memos = sum(1 for e in events
                if e.type == EventType.MEMO_SENT and e.actor_id not in (OWNER, SYSTEM))
    attempts = services.store.get_run(run_id).tester_attempts
    return {
        "usd": round(services.ledger.company_spent(run_id), 6),
        "tokens_in": sum(e.tokens_in for e in llm_calls),
        "tokens_out": sum(e.tokens_out for e in llm_calls),
        "agents_hired": hires,
        "memos_sent": memos,
        "tester_retries": max(attempts - 1, 0),
    }


def git_commit() -> str | None:
    """Short HEAD commit of the aicorp source tree, or None outside a git checkout."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=Path(__file__).resolve().parent,
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = proc.stdout.strip()
    return out if proc.returncode == 0 and out else None


_COLUMNS = ("task", "passed", "hidden_exit", "status", "usd", "tokens", "wall_s", "hires",
            "memos", "retries")
_LEFT = {0, 1, 3}  # text columns are left-aligned, numbers right-aligned


def format_results(results: list[EvalResult]) -> str:
    """Plain-text table: task, passed, hidden exit, status, $, tokens, wall s, hires,
    memos, tester retries, plus a totals line (pass rate, total $)."""
    if not results:
        return "No eval results."
    rows = [
        (r.task, "yes" if r.passed else "no",
         "-" if r.hidden_exit is None else str(r.hidden_exit), r.status, f"{r.usd:.4f}",
         str(r.tokens_in + r.tokens_out), f"{r.wall_s:.1f}", str(r.agents_hired),
         str(r.memos_sent), str(r.tester_retries))
        for r in results
    ]
    widths = [max(len(c), *(len(row[i]) for row in rows)) for i, c in enumerate(_COLUMNS)]

    def line(cells: tuple[str, ...]) -> str:
        return "  ".join(c.ljust(w) if i in _LEFT else c.rjust(w)
                         for i, (c, w) in enumerate(zip(cells, widths, strict=True))).rstrip()

    passed = sum(r.passed for r in results)
    total_usd = sum(r.usd for r in results)
    total_tokens = sum(r.tokens_in + r.tokens_out for r in results)
    out = [line(_COLUMNS), line(tuple("-" * w for w in widths)), *(line(row) for row in rows)]
    out.append("")
    out.append(f"pass rate: {passed}/{len(results)} ({100 * passed / len(results):.0f}%)"
               f"  total $: {total_usd:.4f}  total tokens: {total_tokens}")
    eval_runs = sorted({r.eval_run_id for r in results})
    commits = sorted({r.git_commit for r in results if r.git_commit})
    out.append(f"eval run: {', '.join(eval_runs)}"
               + (f"  commit: {', '.join(commits)}" if commits else ""))
    return "\n".join(out)
