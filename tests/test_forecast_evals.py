"""V6 acceptance (Part D): "forecast within a reasonable band of actual spend across the
eval set". Runs a representative subset of the golden tasks with their scripted fake LLMs
(easy / medium / hard code tasks and content tasks, about a minute), then checks the
recorded forecast-vs-actual: hit rate >= MIN_HIT_RATE (docs/decisions.md "V6 S2")."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aicorp.config import Settings
from aicorp.evals.forecast_check import (
    MIN_HIT_RATE,
    ForecastRow,
    format_forecast_check,
    forecast_rows,
    summarize_forecasts,
)
from aicorp.evals.runner import run_evals
from aicorp.services import build_services

TASKS_DIR = Path(__file__).resolve().parents[1] / "evals" / "tasks"
SUBSET = ["01_fizzbuzz", "05_url_shortener", "12_temperature", "20_text_wrap",
          "26_mini_sql", "30_build_order", "c01_match_preview", "c02_explainer_series"]


def test_summary_math() -> None:
    rows = [
        ForecastRow(task="a", actual_usd=1.0, expected_usd=1.2, low_usd=0.5, high_usd=2.0),
        ForecastRow(task="b", actual_usd=3.0, expected_usd=1.5, low_usd=0.5, high_usd=2.0),
        ForecastRow(task="c", actual_usd=1.0),  # no forecast: a miss
    ]
    s = summarize_forecasts(rows)
    assert (s["tasks"], s["forecast"], s["inside"]) == (3, 2, 1)
    assert s["hit_rate"] == pytest.approx(1 / 3) and not s["ok"]
    assert s["mean_abs_pct_error"] == pytest.approx((0.2 + 0.5) / 2)
    assert "1/3 tasks" in format_forecast_check(rows)
    # a forecaster that fails on most tasks cannot pass (V6 review)
    one_hit = [ForecastRow(task="h", actual_usd=1.0, expected_usd=1.0, low_usd=0.5, high_usd=2.0)]
    none = [ForecastRow(task=f"n{i}", actual_usd=1.0) for i in range(19)]
    assert not summarize_forecasts(one_hit + none)["ok"]
    assert not summarize_forecasts([])["ok"]


def test_forecast_band_hit_rate_across_the_eval_set(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AICORP_EVAL_DATASET_DIR", str(tmp_path / "dataset"))
    results = run_evals(settings, tasks_dir=TASKS_DIR, names=SUBSET, fake=True)
    assert [r.task for r in results] == SUBSET
    services = build_services(settings)
    try:
        rows = forecast_rows(services, results)
    finally:
        services.store.close()
    assert all(r.has_forecast for r in rows), [r.task for r in rows if not r.has_forecast]
    # the first task had no history; later ones are calibrated by the earlier eval runs
    assert "no history" in rows[0].basis
    assert rows[-1].basis.startswith("history:")
    summary = summarize_forecasts(rows)
    print("\n" + format_forecast_check(rows))
    assert summary["hit_rate"] >= MIN_HIT_RATE, format_forecast_check(rows)
    assert summary["ok"]
    # recorded with the eval run's dataset export
    root = tmp_path / "dataset" / results[0].eval_run_id
    recorded = [json.loads(line) for line in
                (root / "forecast.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["task"] for r in recorded] == SUBSET
    assert all("actual_usd" in r and "low_usd" in r and "inside" in r for r in recorded)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["forecast"]["hit_rate"] == summary["hit_rate"]
