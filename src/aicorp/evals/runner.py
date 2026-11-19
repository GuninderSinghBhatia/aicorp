"""Eval runner. V2 stream S5 Evals implements. Part C 2.17.

Tasks live in evals/tasks/<name>.yaml at the repo root: prompt, budget_usd, hidden test
files (path -> content) and an optional `fake_script` for offline runs.

V3 fix (verdict integrity): hidden eval suites run through the run's sandbox
(services.sandboxes, i.e. Docker when the run used Docker), never directly on the host.
The hidden tests are written to a private host dir OUTSIDE the workspace, mounted
read-only (ro_mount "eval_hidden") and run by path with tools/test_runner's isolated
runner: `python -I` + bootstrap (a workspace pytest.py cannot replace pytest),
--noconftest, plugin autoload off, and a JUnit report that must agree with the exit code.

V5 (S5): content tasks (kind: content) run on the content_studio template; their hidden
suite is the rubric checks in evals/content.py. Every eval run is exported as a trace
dataset (evals/dataset.py) right after its last task.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from ulid import ULID

from aicorp.models.evals import EvalResult
from aicorp.models.events import EventType
from aicorp.models.org import OWNER, SYSTEM, new_id
from aicorp.tools.test_runner import IsolatedTestRunResult, parse_junit_counts

if TYPE_CHECKING:
    from aicorp.config import Settings
    from aicorp.evals.content import RubricCheckResult
    from aicorp.evals.tasks import EvalTask
    from aicorp.runtime.fake_llm import FakeLLM
    from aicorp.services import Services

_log = logging.getLogger(__name__)

HIDDEN_TEST_COMMAND = "python -m pytest -q -p no:cacheprovider"
HIDDEN_DIR_PREFIX = "_hidden_tests_"
EVAL_HIDDEN_MOUNT = "eval_hidden"

# Exit code, pytest summary and JUnit counts (verdict_ok). Kept under its V2 name.
HiddenSuiteResult = IsolatedTestRunResult


def parse_junit(path: Path) -> tuple[int, int, int] | None:
    """(tests, failures, errors) summed over every <testsuite> in a JUnit XML file, or
    None when the file is missing or not valid JUnit XML."""
    counts = parse_junit_counts(path)
    return None if counts is None else counts[:3]


def run_evals(settings: Settings, *, tasks_dir: Path, names: list[str] | None = None,
              fake: bool = False) -> list[EvalResult]:
    """For each task: start a run (auto-approve), run the hidden tests AFTER the run ends
    (builders never see them) in the run's sandbox for a REAL exit code, compute metrics
    from the event log, store an EvalResult per task (store.record_eval_result)."""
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
    results = [_run_one(settings, p, eval_run_id=eval_run_id, commit=commit, fake=fake)
               for p in paths]
    if results:
        from aicorp.evals.dataset import export_after_run

        export_after_run(settings, eval_run_id, Path(tasks_dir))
    return results


def _run_one(settings: Settings, path: Path, *, eval_run_id: str, commit: str | None,
             fake: bool) -> EvalResult:
    from aicorp.evals.content import run_rubric_checks
    from aicorp.evals.tasks import CONTENT_TEMPLATE, build_fake_llm, load_task
    from aicorp.runtime.company import Company
    from aicorp.runtime.fake_llm import FakeLLM
    from aicorp.services import build_services

    run_id: str | None = None
    services: Services | None = None
    started = time.monotonic()
    try:
        task = load_task(path)
        content = task.kind == "content"
        llm = None
        if fake:
            llm = build_fake_llm(task)
            if not content:
                llm = _with_fake_acceptance_tests(llm, task)
        services = build_services(settings, llm=llm)
        company = Company(services)
        try:
            report = company.start(task.prompt, budget_usd=task.budget_usd,
                                   template=CONTENT_TEMPLATE if content else "code_company")
            run_id = report.run_id
            if report.awaiting_approval:
                report = company.approve(run_id)
        finally:
            company.close()
        wall_s = time.monotonic() - started
        hidden: HiddenSuiteResult | RubricCheckResult = (
            run_rubric_checks(services, run_id, task) if content
            else run_hidden_tests(services, run_id, task))
        result = EvalResult(
            eval_run_id=eval_run_id, task=task.name, run_id=run_id, git_commit=commit,
            passed=report.status == "finished" and hidden.verdict_ok,
            hidden_exit=hidden.exit_code, status=report.status, wall_s=round(wall_s, 3),
            **run_metrics(services, run_id),
        )
    except Exception as exc:  # noqa: BLE001 - one task never stops the eval run
        _log.warning("eval task %s errored: %s: %s", path.stem, type(exc).__name__, exc,
                     exc_info=True)
        metrics: dict[str, float | int] = {}
        if services is not None and run_id is not None:
            try:
                metrics = run_metrics(services, run_id)
            except Exception:  # noqa: BLE001 - best effort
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


def _with_fake_acceptance_tests(llm: FakeLLM, task: EvalTask) -> FakeLLM:
    """Offline runs: script the tester's acceptance-test call (a code verdict needs an
    acceptance suite) with the test modules of the task's fake solution."""
    from aicorp.runtime.fake_llm import tool_call

    files = {PurePosixPath(p).name: c for p, c in (task.fake_script.files.items()
                                                   if task.fake_script else [])
             if PurePosixPath(p).name.startswith("test_") and p.endswith(".py")}
    if files:
        llm.add("tester@prepare", tool_call("write_acceptance_tests", {"files": files}))
    return llm


def run_hidden_tests(services: Services, run_id: str, task: EvalTask) -> HiddenSuiteResult:
    """Run the hidden tests in the run's sandbox (read-only mount, nothing copied into the
    workspace), log one eval.hidden_tests event, then close the sandbox again."""
    from aicorp.workspace.sandbox import sandbox_for

    ws = services.workspaces.get(run_id)
    dirname = f"{HIDDEN_DIR_PREFIX}{str(ULID()).lower()}"
    try:
        sandbox = sandbox_for(services, run_id)
        result = run_hidden_suite(Path(ws.root), task.hidden_tests, dirname=dirname,
                                  timeout_s=services.settings.shell_timeout_s,
                                  output_cap=services.settings.shell_output_cap_chars,
                                  sandbox=sandbox)
    finally:
        mgr = getattr(services, "sandboxes", None)
        if mgr is not None and callable(getattr(mgr, "close", None)):
            try:
                mgr.close(run_id)  # the finished run's sandbox was only reopened for this
            except Exception:  # noqa: BLE001 - best effort
                _log.warning("sandbox close failed for run %s", run_id, exc_info=True)
    services.store.events.emit(
        run_id, EventType.EVAL_HIDDEN_TESTS, SYSTEM,
        payload={"tool": "eval_hidden_tests", "task": task.name, "ok": result.verdict_ok,
                 "exit_code": result.exit_code, "junit_ok": result.junit_ok,
                 "disagree": result.disagree, "files": sorted(task.hidden_tests),
                 "dir": dirname, "counts": result.counts_line(),
                 "sandbox": getattr(sandbox, "kind", "unknown"), "agent_name": "evals"},
    )
    return result


def _safe_rel(rel: str) -> PurePosixPath:
    p = PurePosixPath(rel.replace("\\", "/"))
    if p.is_absolute() or not p.parts or ".." in p.parts or ":" in rel:
        raise ValueError(f"invalid hidden test path {rel!r}")
    return p


def run_hidden_suite(root: Path, hidden_tests: dict[str, str], *, dirname: str,
                     timeout_s: float = 60, output_cap: int = 20_000,
                     sandbox: Any = None) -> HiddenSuiteResult:
    """Write hidden_tests to a private host dir OUTSIDE root (named `dirname`), mount it
    read-only into `sandbox` (default: a SubprocessSandbox of root) and run it by path
    with the isolated runner (JUnit cross-check). The solution is imported from root (the
    bootstrap appends the workspace to sys.path). The host dir is always removed. Use
    `.verdict_ok`: exit code, summary line and JUnit report must all say green."""
    from aicorp.tools.test_runner import run_tests, scratch_mkdtemp
    from aicorp.workspace.manager import Workspace
    from aicorp.workspace.sandbox import SubprocessSandbox

    holder = Path(scratch_mkdtemp("aicorp-eval-hidden-"))
    target = holder / dirname
    try:
        for rel, content in hidden_tests.items():
            dest = target.joinpath(*_safe_rel(rel).parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        res = run_tests(Workspace(root.name, root), HIDDEN_TEST_COMMAND, "",
                        timeout_s=timeout_s, output_cap=output_cap,
                        sandbox=sandbox if sandbox is not None else SubprocessSandbox(root),
                        ro_mounts={EVAL_HIDDEN_MOUNT: target},
                        mounted_target=EVAL_HIDDEN_MOUNT, isolated=True)
        assert isinstance(res, IsolatedTestRunResult)
        return res
    finally:
        shutil.rmtree(holder, ignore_errors=True)


def run_metrics(services: Services, run_id: str) -> dict[str, float | int]:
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
