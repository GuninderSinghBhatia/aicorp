"""Forecast vs actual spend across an eval run (V6 S2; Part D V6 acceptance: "forecast
within a reasonable band of actual spend across the eval set").

Per eval task: the forecast the owner saw at approval (the run's org.forecast event) next
to the run's actual spend (EvalResult.usd, from the ledger). Summary: hit rate (actual
inside [low_usd, high_usd]) and mean absolute % error of the expected value.

run_evals records it with every eval run: the dataset export (evals/dataset.py) writes
forecast.jsonl and a "forecast" summary in manifest.json. Print it again with:

    python -m aicorp.evals.forecast_check [--eval-run ID]
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

if TYPE_CHECKING:
    from aicorp.models.evals import EvalResult
    from aicorp.services import Services

# Acceptance threshold (docs/decisions.md "V6 S2"): actual spend inside the band for at
# least this share of the eval tasks that have a forecast.
MIN_HIT_RATE = 0.8


class ForecastRow(BaseModel):
    task: str
    run_id: str | None = None
    status: str = ""
    actual_usd: float = 0.0
    expected_usd: float | None = None  # None: the run has no org.forecast
    low_usd: float | None = None
    high_usd: float | None = None
    basis: str = ""

    @property
    def has_forecast(self) -> bool:
        return self.expected_usd is not None

    @property
    def inside(self) -> bool:
        return (self.low_usd is not None and self.high_usd is not None
                and self.low_usd - 1e-9 <= self.actual_usd <= self.high_usd + 1e-9)

    @property
    def abs_pct_error(self) -> float | None:
        if self.expected_usd is None or self.actual_usd <= 0:
            return None
        return abs(self.expected_usd - self.actual_usd) / self.actual_usd


def forecast_rows(services: Services, results: Sequence[EvalResult]) -> list[ForecastRow]:
    from aicorp.models.events import EventType

    rows = []
    for r in results:
        row = ForecastRow(task=r.task, run_id=r.run_id, status=r.status, actual_usd=r.usd)
        if r.run_id:
            events = services.store.events.query(r.run_id, types=[EventType.ORG_FORECAST])
            if events:
                p = events[-1].payload
                row = row.model_copy(update={
                    "expected_usd": p.get("expected_usd"), "low_usd": p.get("low_usd"),
                    "high_usd": p.get("high_usd"), "basis": p.get("basis", "")})
        rows.append(row)
    return rows


def summarize_forecasts(rows: Sequence[ForecastRow]) -> dict[str, Any]:
    """tasks, forecast (tasks with a forecast), inside, hit_rate, mean_abs_pct_error,
    threshold, ok (hit_rate >= MIN_HIT_RATE)."""
    with_fc = [r for r in rows if r.has_forecast]
    inside = sum(1 for r in with_fc if r.inside)
    errors = [e for r in with_fc if (e := r.abs_pct_error) is not None]
    # V6 review fix: the hit rate is over ALL tasks. A task with no forecast (the forecaster
    # crashed, or the run never reached approval) is a miss, not a task to leave out, so a
    # forecaster that fails on most tasks cannot report ok.
    hit = inside / len(rows) if rows else 0.0
    return {
        "tasks": len(rows),
        "forecast": len(with_fc),
        "inside": inside,
        "hit_rate": round(hit, 6),
        "mean_abs_pct_error": round(sum(errors) / len(errors), 6) if errors else None,
        "threshold": MIN_HIT_RATE,
        "ok": bool(with_fc) and hit >= MIN_HIT_RATE,
    }


def format_forecast_check(rows: Sequence[ForecastRow]) -> str:
    if not rows:
        return "No eval results."
    out = ["task                      actual     expected   low        high       in band"]
    for r in rows:
        if not r.has_forecast:
            out.append(f"{r.task:<25} {r.actual_usd:>9.4f}  (no forecast)")
            continue
        out.append(f"{r.task:<25} {r.actual_usd:>9.4f}  {r.expected_usd:>9.4f}  "
                   f"{r.low_usd:>9.4f}  {r.high_usd:>9.4f}  {'yes' if r.inside else 'NO'}")
    s = summarize_forecasts(rows)
    mape = s["mean_abs_pct_error"]
    out.append("")
    out.append(f"forecast hit rate: {s['inside']}/{s['tasks']} tasks ({s['hit_rate']:.0%}, "
               f"threshold {s['threshold']:.0%})  mean abs % error: "
               + ("-" if mape is None else f"{mape:.1%}"))
    return "\n".join(out)


def main(argv: Sequence[str] | None = None) -> int:
    from aicorp.config import Settings
    from aicorp.evals.dataset import latest_eval_run_id
    from aicorp.runtime.fake_llm import FakeLLM
    from aicorp.services import build_services

    ap = argparse.ArgumentParser(prog="python -m aicorp.evals.forecast_check",
                                 description="Forecast vs actual spend of an eval run.")
    ap.add_argument("--eval-run", default=None, help="eval run id (default: the latest)")
    args = ap.parse_args(argv)
    services = build_services(Settings.from_env(), llm=FakeLLM())
    try:
        eval_run = args.eval_run or latest_eval_run_id(services)
        if eval_run is None:
            print("no eval results in the database", file=sys.stderr)
            return 2
        rows = forecast_rows(services, services.store.list_eval_results(eval_run))
        print(format_forecast_check(rows))
        return 0 if summarize_forecasts(rows)["ok"] else 1
    finally:
        services.store.close()


if __name__ == "__main__":
    raise SystemExit(main())
