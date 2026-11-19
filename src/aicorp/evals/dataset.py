"""Eval run traces as a dataset (V5 S5, Part C 2.17: "keep every run's event log as the
trace dataset for analysis").

Layout, one directory per eval run (one `aicorp eval` invocation):

    <dataset dir>/<eval_run_id>/
        manifest.json            eval run id, commit, task count, summary (pass rate, mean
                                 $ and tokens), schema version, export time
        results.jsonl            one EvalResult per line (+ task kind and difficulty)
        traces/<task>.events.jsonl   the task run's full event log, one Event per line,
                                 in seq order (hash-chain fields included when present)
        forecast.jsonl           V6: per task, the cost forecast shown at approval next to
                                 the actual spend (manifest "forecast": hit rate, error)

The dataset dir is $AICORP_EVAL_DATASET_DIR, else <AICORP_HOME>/eval_dataset. `run_evals`
exports every eval run automatically; export again (or elsewhere) with:

    python -m aicorp.evals.dataset [--eval-run ID] [--out DIR] [--tasks-dir evals/tasks]

(no --eval-run = the most recent eval run in the database).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aicorp.models.evals import EvalResult

if TYPE_CHECKING:
    from aicorp.config import Settings
    from aicorp.services import Services

SCHEMA_VERSION = 1
DATASET_ENV = "AICORP_EVAL_DATASET_DIR"
DEFAULT_TASKS_DIR = Path("evals/tasks")


def dataset_dir(settings: Settings) -> Path:
    env = os.environ.get(DATASET_ENV, "").strip()
    return Path(env) if env else Path(settings.home) / "eval_dataset"


def summarize(results: Sequence[EvalResult]) -> dict[str, Any]:
    """tasks, passed, pass_rate, mean_usd, mean_tokens (0 for no results)."""
    n = len(results)
    passed = sum(1 for r in results if r.passed)
    return {
        "tasks": n,
        "passed": passed,
        "pass_rate": round(passed / n, 6) if n else 0.0,
        "mean_usd": round(sum(r.usd for r in results) / n, 6) if n else 0.0,
        "mean_tokens": round(sum(r.tokens_in + r.tokens_out for r in results) / n, 3)
        if n else 0.0,
    }


def _task_meta(tasks_dir: Path | None, name: str) -> dict[str, Any]:
    if tasks_dir is None:
        return {}
    path = Path(tasks_dir) / f"{name}.yaml"
    if not path.is_file():
        return {}
    try:
        from aicorp.evals.tasks import load_task

        task = load_task(path)
    except Exception:  # noqa: BLE001 - metadata is optional; the trace still exports
        return {}
    return {"kind": task.kind, "difficulty": task.difficulty}


def _safe_name(name: str) -> str:
    keep = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)
    return keep.strip(".") or "task"


def export_eval_run(services: Services, eval_run_id: str, out_dir: Path, *,
                    tasks_dir: Path | None = None) -> Path:
    """Write <out_dir>/<eval_run_id>/ (manifest, results, traces) and return that path.
    Re-exporting the same eval run overwrites its files."""
    results = services.store.list_eval_results(eval_run_id)
    if not results:
        raise ValueError(f"no eval results for eval run {eval_run_id!r}")
    root = Path(out_dir) / _safe_name(eval_run_id)
    traces = root / "traces"
    traces.mkdir(parents=True, exist_ok=True)
    trace_files: dict[str, str | None] = {}
    with (root / "results.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for r in results:
            row = {**r.model_dump(mode="json"), **_task_meta(tasks_dir, r.task)}
            fh.write(json.dumps(row, sort_keys=True) + "\n")
            if r.run_id is None:
                trace_files[r.task] = None
                continue
            rel = f"traces/{_safe_name(r.task)}.events.jsonl"
            with (root / rel).open("w", encoding="utf-8", newline="\n") as tf:
                for e in services.store.events.query(r.run_id):
                    tf.write(json.dumps(e.model_dump(mode="json"), sort_keys=True) + "\n")
            trace_files[r.task] = rel
    # V6 S2: each task's forecast (org.forecast at approval) next to its actual spend.
    from aicorp.evals.forecast_check import forecast_rows, summarize_forecasts

    fc_rows = forecast_rows(services, results)
    with (root / "forecast.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for row in fc_rows:
            fh.write(json.dumps({**row.model_dump(mode="json"), "inside": row.inside},
                                sort_keys=True) + "\n")
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "eval_run_id": eval_run_id,
        "git_commits": sorted({r.git_commit for r in results if r.git_commit}),
        "exported_at": datetime.now(UTC).isoformat(),
        "summary": summarize(results),
        "forecast": summarize_forecasts(fc_rows),
        "tasks": [r.task for r in results],
        "traces": trace_files,
    }
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                                        encoding="utf-8")
    return root


def load_results(path: Path) -> list[EvalResult]:
    """EvalResults from a dataset's results.jsonl (or its eval-run directory)."""
    path = Path(path)
    if path.is_dir():
        path = path / "results.jsonl"
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(EvalResult.model_validate(json.loads(line)))
    return out


def latest_eval_run_id(services: Services) -> str | None:
    results = services.store.list_eval_results()
    return results[-1].eval_run_id if results else None


def main(argv: Sequence[str] | None = None) -> int:
    from aicorp.config import Settings
    from aicorp.runtime.fake_llm import FakeLLM
    from aicorp.services import build_services

    ap = argparse.ArgumentParser(prog="python -m aicorp.evals.dataset",
                                 description="Export an eval run's traces and results.")
    ap.add_argument("--eval-run", default=None, help="eval run id (default: the latest)")
    ap.add_argument("--out", default=None, help=f"dataset dir (default: ${DATASET_ENV} or "
                                                 "<AICORP_HOME>/eval_dataset)")
    ap.add_argument("--tasks-dir", default=str(DEFAULT_TASKS_DIR))
    args = ap.parse_args(argv)
    settings = Settings.from_env()
    services = build_services(settings, llm=FakeLLM())
    try:
        eval_run = args.eval_run or latest_eval_run_id(services)
        if eval_run is None:
            print("no eval results in the database", file=sys.stderr)
            return 2
        out = Path(args.out) if args.out else dataset_dir(settings)
        try:
            path = export_eval_run(services, eval_run, out, tasks_dir=Path(args.tasks_dir))
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
    finally:
        services.store.close()
    print(path)
    return 0


def export_after_run(settings: Settings, eval_run_id: str, tasks_dir: Path) -> Path | None:
    """Called by run_evals: export to the default dataset dir; never raises."""
    import logging

    from aicorp.runtime.fake_llm import FakeLLM
    from aicorp.services import build_services

    try:
        services = build_services(settings, llm=FakeLLM())
        try:
            return export_eval_run(services, eval_run_id, dataset_dir(settings),
                                   tasks_dir=tasks_dir)
        finally:
            services.store.close()
    except Exception:
        logging.getLogger(__name__).warning("eval dataset export failed for %s", eval_run_id,
                                            exc_info=True)
        return None


if __name__ == "__main__":
    raise SystemExit(main())
