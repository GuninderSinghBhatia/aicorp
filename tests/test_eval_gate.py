"""V5 acceptance: CI blocks a change that drops eval pass rate or raises cost beyond threshold."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aicorp.evals import gate
from aicorp.models.evals import EvalResult


def _results(n: int = 4, *, failing: int = 0, usd: float = 0.02,
             tokens: int = 10_000) -> list[EvalResult]:
    return [EvalResult(eval_run_id="E1", task=f"t{i}", passed=i >= failing,
                       status="finished", usd=usd, tokens_in=tokens, tokens_out=0)
            for i in range(n)]


@pytest.fixture
def baseline() -> dict:
    return gate.baseline_from_results(_results())


def test_same_numbers_pass(baseline: dict) -> None:
    assert gate.check(_results(), baseline).ok


def test_pass_rate_drop_blocks(baseline: dict) -> None:
    rep = gate.check(_results(failing=1), baseline)
    assert not rep.ok and rep.newly_failing == ["t0"]
    assert any("pass rate" in f for f in rep.failures)


def test_cost_rise_beyond_threshold_blocks(baseline: dict) -> None:
    assert gate.check(_results(usd=0.0215), baseline).ok  # +7.5% < 10%
    rep = gate.check(_results(usd=0.03), baseline)  # +50%
    assert not rep.ok and any("cost" in f for f in rep.failures)


def test_token_rise_blocks(baseline: dict) -> None:
    rep = gate.check(_results(tokens=20_000), baseline)
    assert not rep.ok and any("tokens" in f for f in rep.failures)


def test_flag_overrides_threshold(baseline: dict) -> None:
    assert gate.check(_results(usd=0.03), baseline, {"max_cost_increase": 1.0}).ok


def test_new_tasks_are_ignored(baseline: dict) -> None:
    extra = EvalResult(eval_run_id="E1", task="new", passed=False, status="error")
    rep = gate.check([*_results(), extra], baseline)
    assert rep.ok and rep.new_tasks == ["new"]


def _write(tmp_path: Path, results: list[EvalResult], baseline: dict) -> tuple[Path, Path]:
    res = tmp_path / "results.jsonl"
    res.write_text("\n".join(r.model_dump_json() for r in results), encoding="utf-8")
    base = tmp_path / "baseline.json"
    base.write_text(json.dumps(baseline), encoding="utf-8")
    return res, base


def test_cli_exit_codes(tmp_path: Path, baseline: dict) -> None:
    res, base = _write(tmp_path, _results(), baseline)
    assert gate.main(["--results", str(res), "--baseline", str(base)]) == 0
    res, base = _write(tmp_path, _results(failing=2, usd=0.05), baseline)
    assert gate.main(["--results", str(res), "--baseline", str(base)]) == 1
    assert gate.main(["--results", str(res), "--baseline", str(tmp_path / "nope.json")]) == 2


def test_committed_baseline_is_valid() -> None:
    path = Path(__file__).resolve().parents[1] / "evals" / "baseline.json"
    data = gate.load_baseline(path)
    assert len(data["per_task"]) >= 30


def test_require_all_blocks_a_deleted_task(baseline: dict) -> None:
    fewer = _results()[1:]  # t0 removed from the task set
    assert gate.check(fewer, baseline).ok  # subset smoke runs stay allowed
    rep = gate.check(fewer, baseline, require_all=True)
    assert not rep.ok and any("missing" in f for f in rep.failures)
