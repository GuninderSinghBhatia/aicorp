"""V6 S2: per-role model routing tuned from eval data, routing.json, `aicorp routing`,
and Settings.from_env loading the table below explicit AICORP_MODEL_* env vars."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aicorp.config import FAKE_MODEL, Settings
from aicorp.economics.routing import (
    RoleChoice,
    RoutingTable,
    load_routing,
    routing_path,
    save_routing,
    suggest_routing,
)
from aicorp.models.budget import LedgerEntry
from aicorp.models.evals import EvalResult
from aicorp.models.events import EventType
from aicorp.models.org import AgentSpec
from aicorp.models.run import Run

OPUS, SONNET, HAIKU = ("anthropic:claude-opus-5-5", "anthropic:claude-sonnet-5-5",
                       "anthropic:claude-haiku-5-5")


@pytest.fixture
def services(settings: Settings):  # type: ignore[no-untyped-def]
    from aicorp.runtime.fake_llm import FakeLLM
    from aicorp.services import build_services

    svc = build_services(settings, llm=FakeLLM())
    yield svc
    svc.store.close()


def _eval_run(services, *, models: dict[str, str], usd: dict[str, float], passed: bool,  # type: ignore[no-untyped-def]
              eval_run_id: str = "E1", task: str = "t") -> None:
    store = services.store
    run = store.create_run(Run(goal="g", company_budget_usd=1.0))
    for role, model in models.items():
        agent = store.add_agent(AgentSpec(
            run_id=run.id, name=role, role=role, team="t", parent_id=None, reports_to="owner",
            system_prompt="p", tools=[], model=model, budget_usd=0.5, depth=0),
            actor_id="system")
        store.add_ledger_entry(LedgerEntry(run_id=run.id, agent_id=agent.id, model=model,
                                           tokens_in=1, tokens_out=1, usd=usd.get(role, 0.0)))
    store.set_run_status(run.id, "finished", actor_id="system")
    store.record_eval_result(EvalResult(eval_run_id=eval_run_id, task=task, run_id=run.id,
                                        passed=passed, status="finished"))


def _choice(table: RoutingTable, role: str) -> RoleChoice:
    return next(c for c in table.choices if c.role == role)


def test_cheapest_model_within_the_pass_drop_wins(services) -> None:  # type: ignore[no-untyped-def]
    # builder: sonnet passes 10/10 at $0.10, haiku 10/10 at $0.02 -> haiku
    for _ in range(10):
        _eval_run(services, models={"builder": SONNET}, usd={"builder": 0.10}, passed=True)
        _eval_run(services, models={"builder": HAIKU}, usd={"builder": 0.02}, passed=True)
    table = suggest_routing(services, max_pass_drop=0.05)
    c = _choice(table, "builder")
    assert c.model == HAIKU and c.samples == 10 and c.pass_rate == 1.0
    assert c.mean_usd == pytest.approx(0.02)
    assert "cheapest" in c.reason


def test_a_cheaper_model_that_drops_too_much_is_not_chosen(services) -> None:  # type: ignore[no-untyped-def]
    for i in range(10):
        _eval_run(services, models={"tester": OPUS}, usd={"tester": 0.3}, passed=True)
        _eval_run(services, models={"tester": HAIKU}, usd={"tester": 0.01}, passed=i < 8)
    table = suggest_routing(services, max_pass_drop=0.05)
    assert _choice(table, "tester").model == OPUS  # haiku 0.8 < 1.0 - 0.05
    loose = suggest_routing(services, max_pass_drop=0.25)
    assert _choice(loose, "tester").model == HAIKU


def test_one_model_observed_is_kept_and_says_so(services) -> None:  # type: ignore[no-untyped-def]
    _eval_run(services, models={"ceo": SONNET, "builder": HAIKU}, usd={}, passed=True)
    table = suggest_routing(services)
    assert _choice(table, "ceo").model == SONNET
    assert "only one model" in _choice(table, "ceo").reason
    assert table.role_models() == {"ceo": SONNET, "builder": HAIKU}
    assert "E1" in table.source and table.created_at


def test_fake_model_results_are_ignored(services) -> None:  # type: ignore[no-untyped-def]
    _eval_run(services, models={"builder": FAKE_MODEL}, usd={}, passed=True)
    assert suggest_routing(services).choices == []


def test_no_eval_data_gives_an_empty_table(services) -> None:  # type: ignore[no-untyped-def]
    assert suggest_routing(services).choices == []


def test_save_and_load_round_trip(settings: Settings) -> None:
    assert load_routing(settings) is None
    table = RoutingTable(choices=[RoleChoice(role="builder", model=HAIKU, samples=3)],
                         created_at="2026-11-19T00:00:00+00:00", source="eval runs E1")
    path = save_routing(settings, table)
    assert path == routing_path(settings) == settings.home / "routing.json"
    assert load_routing(settings) == table
    path.write_text("{not json", encoding="utf-8")
    assert load_routing(settings) is None  # unreadable -> None


def test_settings_from_env_loads_routing_below_env_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    for var in ("AICORP_MODEL_STRONG", "AICORP_MODEL_CHEAP"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AICORP_HOME", str(home))
    base = Settings.from_env()
    save_routing(base, RoutingTable(choices=[
        RoleChoice(role="ceo", model=OPUS), RoleChoice(role="builder", model=SONNET)]))
    s = Settings.from_env()
    assert s.model_for_role("ceo") == OPUS and s.model_for_role("builder") == SONNET
    assert s.model_for_role("planner") == base.model_for_role("planner")  # default untouched
    monkeypatch.setenv("AICORP_MODEL_STRONG", "x:strong")
    monkeypatch.setenv("AICORP_MODEL_CHEAP", "x:cheap")
    s = Settings.from_env()
    assert s.model_for_role("ceo") == "x:strong"
    assert s.model_for_role("builder") == "x:cheap"  # explicit env beats the table


def test_settings_from_env_survives_a_broken_routing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "routing.json").write_text("[]", encoding="utf-8")
    monkeypatch.setenv("AICORP_HOME", str(home))
    assert Settings.from_env().role_models["default"]


def test_cli_routing_show_suggest_apply(
    settings: Settings, services, monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
    capsys: pytest.CaptureFixture[str],
) -> None:
    from aicorp import cli

    for var in ("AICORP_MODEL_STRONG", "AICORP_MODEL_CHEAP"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AICORP_HOME", str(settings.home))
    assert cli.main(["routing"]) == 0
    assert "No routing table" in capsys.readouterr().out
    assert cli.main(["routing", "apply"]) == 1  # no eval data: nothing to apply
    assert not routing_path(settings).exists()
    capsys.readouterr()
    for _ in range(3):
        _eval_run(services, models={"builder": SONNET}, usd={"builder": 0.1}, passed=True)
        _eval_run(services, models={"builder": HAIKU}, usd={"builder": 0.01}, passed=True)
    assert cli.main(["routing", "suggest"]) == 0
    out = capsys.readouterr().out
    assert HAIKU in out and "aicorp routing apply" in out
    assert not routing_path(settings).exists()  # suggest never writes
    assert cli.main(["routing", "apply", "--max-pass-drop", "0.1"]) == 0
    saved = json.loads(routing_path(settings).read_text(encoding="utf-8"))
    assert saved["choices"][0]["model"] == HAIKU
    assert cli.main(["routing", "show"]) == 0
    assert HAIKU in capsys.readouterr().out
    # the change is an event (pseudo-run "routing")
    applied = services.store.events.query("routing")
    assert applied and applied[-1].payload["tool"] == "routing_apply"
    assert applied[-1].payload["role_models"] == {"builder": HAIKU}
    assert applied[-1].type == EventType.TOOL_CALL
