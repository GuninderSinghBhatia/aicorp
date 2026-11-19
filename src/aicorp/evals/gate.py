"""Eval regression gate (V5 S5, Part C 2.17, Part D V5: "CI blocks a change that drops eval
pass rate or raises cost beyond threshold").

Compares an eval run against the committed baseline (evals/baseline.json) and exits
non-zero when the change is worse beyond the thresholds:

    python -m aicorp.evals.gate                        # latest eval run in $AICORP_HOME
    python -m aicorp.evals.gate --eval-run ID          # one stored eval run
    python -m aicorp.evals.gate --results DIR_OR_JSONL # a dataset export (results.jsonl)
    python -m aicorp.evals.gate --write-baseline       # store the run as the new baseline

Rules (`current` and `baseline` are summaries over the SAME tasks: the tasks of the
current run that the baseline knows; tasks the baseline does not know are listed and
ignored, so a subset smoke run compares like with like):

- pass rate:  fail if current < baseline - max_pass_rate_drop      (absolute, 0..1)
- mean $:     fail if current > baseline * (1 + max_cost_increase)  (relative)
- mean tokens: fail if current > baseline * (1 + max_tokens_increase) (relative)

Thresholds come from the CLI flags, else the baseline file's "thresholds", else the
defaults below. Exit codes: 0 pass, 1 regression (blocked), 2 usage error (no results,
no baseline, nothing in common).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aicorp.evals.dataset import latest_eval_run_id, load_results, summarize
from aicorp.models.evals import EvalResult

DEFAULT_BASELINE = Path("evals/baseline.json")
DEFAULT_THRESHOLDS: dict[str, float] = {
    "max_pass_rate_drop": 0.0,
    "max_cost_increase": 0.10,
    "max_tokens_increase": 0.10,
}
EXIT_PASS = 0
EXIT_BLOCKED = 1
EXIT_USAGE = 2
_EPS = 1e-9


class GateError(Exception):
    """Usage problem: nothing to compare (exit 2)."""


@dataclass
class GateReport:
    ok: bool
    current: dict[str, Any]
    baseline: dict[str, Any]
    thresholds: dict[str, float]
    failures: list[str] = field(default_factory=list)
    compared_tasks: list[str] = field(default_factory=list)
    new_tasks: list[str] = field(default_factory=list)
    newly_failing: list[str] = field(default_factory=list)

    def format(self) -> str:
        c, b, t = self.current, self.baseline, self.thresholds
        lines = [
            (f"eval gate: {'PASS' if self.ok else 'BLOCKED'} "
             f"({len(self.compared_tasks)} task(s) compared)"),
            (f"  pass rate   {c['pass_rate']:.3f} vs baseline {b['pass_rate']:.3f} "
             f"(max drop {t['max_pass_rate_drop']:.3f})"),
            (f"  mean $      {c['mean_usd']:.6f} vs baseline {b['mean_usd']:.6f} "
             f"(max +{100 * t['max_cost_increase']:.1f}%)"),
            (f"  mean tokens {c['mean_tokens']:.1f} vs baseline {b['mean_tokens']:.1f} "
             f"(max +{100 * t['max_tokens_increase']:.1f}%)"),
        ]
        if self.newly_failing:
            lines.append(f"  newly failing: {', '.join(self.newly_failing)}")
        if self.new_tasks:
            lines.append(f"  not in baseline (ignored): {', '.join(self.new_tasks)}")
        lines += [f"  FAIL: {f}" for f in self.failures]
        return "\n".join(lines)


def baseline_from_results(results: Sequence[EvalResult], *,
                          thresholds: dict[str, float] | None = None,
                          note: str = "") -> dict[str, Any]:
    """Baseline document: overall summary, per-task numbers and the thresholds."""
    return {
        "schema_version": 1,
        "created_at": datetime.now(UTC).isoformat(),
        "note": note,
        "git_commits": sorted({r.git_commit for r in results if r.git_commit}),
        "eval_run_ids": sorted({r.eval_run_id for r in results}),
        **summarize(results),
        "thresholds": dict(thresholds or DEFAULT_THRESHOLDS),
        "per_task": {
            r.task: {"passed": r.passed, "usd": round(r.usd, 6),
                     "tokens": r.tokens_in + r.tokens_out}
            for r in sorted(results, key=lambda r: r.task)
        },
    }


def _baseline_summary(baseline: dict[str, Any], tasks: list[str]) -> dict[str, Any]:
    per = baseline["per_task"]
    n = len(tasks)
    passed = sum(1 for t in tasks if per[t]["passed"])
    return {
        "tasks": n,
        "passed": passed,
        "pass_rate": passed / n,
        "mean_usd": sum(float(per[t]["usd"]) for t in tasks) / n,
        "mean_tokens": sum(float(per[t]["tokens"]) for t in tasks) / n,
    }


def resolve_thresholds(baseline: dict[str, Any],
                       overrides: Mapping[str, float | None] | None = None) -> dict[str, float]:
    out = dict(DEFAULT_THRESHOLDS)
    for k, v in (baseline.get("thresholds") or {}).items():
        if k in out and v is not None:
            out[k] = float(v)
    for k, v in (overrides or {}).items():
        if k in out and v is not None:
            out[k] = float(v)
    for k, v in out.items():
        if v < 0:
            raise GateError(f"threshold {k} must be >= 0 (got {v})")
    return out


def check(results: Sequence[EvalResult], baseline: dict[str, Any],
          thresholds: Mapping[str, float | None] | None = None, *,
          require_all: bool = False) -> GateReport:
    """Compare `results` (one eval run) with `baseline`; see the module doc for the rules."""
    if not results:
        raise GateError("no eval results to check")
    t = resolve_thresholds(baseline, thresholds)
    per = baseline.get("per_task") or {}
    by_task = {r.task: r for r in results}
    if per:
        compared = sorted(name for name in by_task if name in per)
        new = sorted(name for name in by_task if name not in per)
        if not compared:
            raise GateError("none of the evaluated tasks is in the baseline")
        current = summarize([by_task[n] for n in compared])
        base = _baseline_summary(baseline, compared)
        newly_failing = [n for n in compared if per[n]["passed"] and not by_task[n].passed]
    else:  # summary-only baseline: compare the whole run
        compared, new, newly_failing = sorted(by_task), [], []
        current = summarize(list(results))
        base = {k: float(baseline[k]) for k in ("pass_rate", "mean_usd", "mean_tokens")}
    failures = []
    if require_all and per:
        missing = sorted(set(per) - set(by_task))
        if missing:  # e.g. a newly failing task deleted to get past the gate
            failures.append(f"baseline task(s) missing from this run: {', '.join(missing)}")
    if current["pass_rate"] < base["pass_rate"] - t["max_pass_rate_drop"] - _EPS:
        failures.append(f"pass rate dropped: {current['pass_rate']:.3f} < "
                        f"{base['pass_rate']:.3f} - {t['max_pass_rate_drop']:.3f}")
    if current["mean_usd"] > base["mean_usd"] * (1 + t["max_cost_increase"]) + _EPS:
        failures.append(f"mean cost rose: ${current['mean_usd']:.6f} > "
                        f"${base['mean_usd']:.6f} * {1 + t['max_cost_increase']:.3f}")
    if current["mean_tokens"] > base["mean_tokens"] * (1 + t["max_tokens_increase"]) + _EPS:
        failures.append(f"mean tokens rose: {current['mean_tokens']:.1f} > "
                        f"{base['mean_tokens']:.1f} * {1 + t['max_tokens_increase']:.3f}")
    return GateReport(ok=not failures, current=current, baseline=base, thresholds=t,
                      failures=failures, compared_tasks=compared, new_tasks=new,
                      newly_failing=newly_failing)


def load_baseline(path: Path) -> dict[str, Any]:
    if not Path(path).is_file():
        raise GateError(f"baseline not found: {path}")
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not ({"pass_rate", "mean_usd", "mean_tokens"} <= set(data)):
        raise GateError(f"baseline {path} needs pass_rate, mean_usd and mean_tokens")
    return data


def _load_current(args: argparse.Namespace) -> list[EvalResult]:
    if args.results:
        return load_results(Path(args.results))
    from aicorp.config import Settings
    from aicorp.runtime.fake_llm import FakeLLM
    from aicorp.services import build_services

    services = build_services(Settings.from_env(), llm=FakeLLM())
    try:
        eval_run = args.eval_run or latest_eval_run_id(services)
        if eval_run is None:
            raise GateError("no eval results in the database (run `aicorp eval` first)")
        return services.store.list_eval_results(eval_run)
    finally:
        services.store.close()


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m aicorp.evals.gate",
                                 description="Block eval regressions against a baseline.")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--eval-run", default=None, help="eval run id (default: the latest)")
    src.add_argument("--results", default=None,
                     help="a dataset export dir or results.jsonl instead of the database")
    ap.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    ap.add_argument("--max-pass-rate-drop", type=float, default=None,
                    help="allowed absolute pass-rate drop, 0..1")
    ap.add_argument("--max-cost-increase", type=float, default=None,
                    help="allowed relative rise of mean $ per task (0.1 = +10%%)")
    ap.add_argument("--max-tokens-increase", type=float, default=None,
                    help="allowed relative rise of mean tokens per task")
    ap.add_argument("--write-baseline", action="store_true",
                    help="write the current results as the baseline instead of checking")
    ap.add_argument("--note", default="", help="note stored with --write-baseline")
    ap.add_argument("--require-all", action="store_true",
                    help="fail when a baseline task is missing from the run (CI full runs)")
    args = ap.parse_args(argv)
    overrides: dict[str, float | None] = {"max_pass_rate_drop": args.max_pass_rate_drop,
                                          "max_cost_increase": args.max_cost_increase,
                                          "max_tokens_increase": args.max_tokens_increase}
    try:
        results = _load_current(args)
        if not results:
            raise GateError("no eval results to check")
        if args.write_baseline:
            old: dict[str, Any] = {}
            if Path(args.baseline).is_file():
                old = load_baseline(Path(args.baseline))
            doc = baseline_from_results(results, note=args.note,
                                        thresholds=resolve_thresholds(old, overrides))
            Path(args.baseline).write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n",
                                           encoding="utf-8")
            print(f"wrote baseline {args.baseline}: {doc['tasks']} task(s), pass rate "
                  f"{doc['pass_rate']:.3f}, mean $ {doc['mean_usd']:.6f}, "
                  f"mean tokens {doc['mean_tokens']:.1f}")
            return EXIT_PASS
        report = check(results, load_baseline(Path(args.baseline)), overrides,
                       require_all=args.require_all)
    except (GateError, OSError, ValueError) as e:
        print(f"eval gate: error: {e}", file=sys.stderr)
        return EXIT_USAGE
    print(report.format())
    return EXIT_PASS if report.ok else EXIT_BLOCKED


if __name__ == "__main__":
    raise SystemExit(main())
