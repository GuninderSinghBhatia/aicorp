"""Eval runner. V2 stream S5 Evals implements. Part C 2.17.

Tasks live in evals/tasks/<name>.yaml at the repo root: prompt, budget_usd, hidden test
files (path -> content) and an optional `fake_script` for offline runs.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from aicorp.models.evals import EvalResult

if TYPE_CHECKING:
    from aicorp.config import Settings


def run_evals(settings: "Settings", *, tasks_dir: Path, names: list[str] | None = None,
              fake: bool = False) -> list[EvalResult]:
    """For each task: start a run (auto-approve), copy the hidden tests into the workspace
    AFTER the run ends (builders never see them), run them for a REAL exit code, compute
    metrics from the event log, store an EvalResult per task (store.record_eval_result)."""
    raise NotImplementedError("V2 S5 Evals")


def format_results(results: list[EvalResult]) -> str:
    """Plain-text table: task, passed, hidden exit, status, $, tokens, wall s, hires,
    memos, tester retries, plus a totals line (pass rate, total $)."""
    raise NotImplementedError("V2 S5 Evals")
