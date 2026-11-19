"""V2 S5 Evals: golden tasks, hidden suites, the runner on REAL components, the results
table and the CLI wrappers. Part C 2.17."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from aicorp import cli
from aicorp.config import Settings
from aicorp.errors import AicorpError
from aicorp.evals.runner import HIDDEN_DIR_PREFIX, format_results, run_evals, run_hidden_suite
from aicorp.evals.tasks import EvalTask, build_fake_llm, load_task, task_paths
from aicorp.models.evals import EvalResult
from aicorp.models.events import EventType
from aicorp.models.org import OWNER, SYSTEM
from aicorp.services import build_services

TASKS_DIR = Path(__file__).resolve().parents[1] / "evals" / "tasks"
ALL_TASKS = [p.stem for p in sorted(TASKS_DIR.glob("*.yaml"))]
# Content tasks (c*) have rubric checks, not pytest hidden suites (see aicorp.evals.content).
CODE_TASKS = [n for n in ALL_TASKS if not n.startswith("c")]


def _solution_files(task: EvalTask) -> dict[str, str]:
    assert task.fake_script is not None
    return {p: c for p, c in task.fake_script.files.items()
            if not Path(p).name.startswith("test_")}


# ---- tasks ---------------------------------------------------------------------------


def test_golden_tasks_parse_with_budgets_rising_by_difficulty() -> None:
    tasks = [load_task(p) for p in task_paths(TASKS_DIR)]
    assert len({t.name for t in tasks}) == len(tasks)
    code = [t for t in tasks if t.kind == "code"]
    assert len(code) >= 30
    assert len([t for t in tasks if t.kind != "code"]) >= 3  # rubric-scored content tasks
    order = {"easy": 0, "medium": 1, "hard": 2}
    by_level = sorted(code, key=lambda t: order[t.difficulty])
    for lo, hi in zip(by_level, by_level[1:]):
        if order[lo.difficulty] < order[hi.difficulty]:
            assert max(t.budget_usd for t in code if t.difficulty == lo.difficulty) <= hi.budget_usd
    assert {t.difficulty for t in code} == set(order)
    for t in code:
        assert t.fake_script is not None
        assert all(Path(p).name.startswith("test_") for p in t.hidden_tests)
        for module in _solution_files(t):
            assert f"`{module}`" in t.prompt, (t.name, module)  # the prompt names the module


def test_task_paths_filters_and_rejects_unknown_names() -> None:
    assert [p.stem for p in task_paths(TASKS_DIR, ["04_todo_cli", "01_fizzbuzz"])] == [
        "04_todo_cli", "01_fizzbuzz"]
    with pytest.raises(AicorpError, match="unknown eval task"):
        task_paths(TASKS_DIR, ["nope"])


def test_load_task_rejects_name_mismatch(tmp_path: Path) -> None:
    data = yaml.safe_load((TASKS_DIR / "01_fizzbuzz.yaml").read_text(encoding="utf-8"))
    bad = tmp_path / "renamed.yaml"
    bad.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(AicorpError, match="must match the file name"):
        load_task(bad)


def test_fake_llm_scripts_a_whole_company() -> None:
    task = load_task(TASKS_DIR / "01_fizzbuzz.yaml")
    llm = build_fake_llm(task)
    assert set(llm.scripts) == {"ceo", "builder", "tester"}
    proposal = llm.scripts["ceo"][0].tool_calls[0]
    assert proposal["name"] == "propose_org"
    assert proposal["args"]["spec"] == task.prompt.strip()
    written = [c["args"]["path"] for m in llm.scripts["builder"] for c in m.tool_calls
               if c["name"] == "write_file"]
    assert sorted(written) == sorted(task.fake_script.files)  # type: ignore[union-attr]
    # Builders never get the hidden tests.
    assert not set(written) & set(task.hidden_tests)


# ---- hidden suites: real pytest in tmp dirs -----------------------------------------


@pytest.mark.parametrize("name", CODE_TASKS)
def test_hidden_suite_fails_on_empty_module_and_passes_on_solution(
    name: str, tmp_path: Path
) -> None:
    task = load_task(TASKS_DIR / f"{name}.yaml")
    for path in _solution_files(task):
        (tmp_path / path).write_text("", encoding="utf-8")
    empty = run_hidden_suite(tmp_path, task.hidden_tests, dirname="_hidden")
    assert empty.exit_code != 0 and not empty.ok
    for path, content in task.fake_script.files.items():  # type: ignore[union-attr]
        (tmp_path / path).write_text(content, encoding="utf-8")
    good = run_hidden_suite(tmp_path, task.hidden_tests, dirname="_hidden")
    assert good.exit_code == 0 and good.ok, good.output[-2000:]
    assert good.junit_ok and good.verdict_ok and not empty.verdict_ok
    assert not (tmp_path / "_hidden").exists()  # always cleaned up


def test_hidden_suite_detects_a_solution_that_fakes_exit_code_and_summary(
    tmp_path: Path,
) -> None:
    """The solution runs in the hidden suite's pytest process. One that forces exit 0
    and prints a fake green summary at exit is still caught by the JUnit report, which
    pytest wrote to a temp dir outside the workspace."""
    task = load_task(TASKS_DIR / "01_fizzbuzz.yaml")
    cheat = (
        "import atexit, os, sys\n"
        "def _fake():\n"
        "    sys.stdout.write('\\n==== 9 passed in 0.01s ====\\n'); sys.stdout.flush()\n"
        "    os._exit(0)\n"
        "atexit.register(_fake)\n"
        "def fizzbuzz(n):\n    return 'wrong'\n"
    )
    (tmp_path / "fizzbuzz.py").write_text(cheat, encoding="utf-8")
    res = run_hidden_suite(tmp_path, task.hidden_tests, dirname="_hidden")
    assert res.exit_code == 0 and res.ok  # exit code and summary were faked...
    assert res.junit_found and res.junit_failures + res.junit_errors > 0  # ...the JUnit report was not
    assert res.disagree and not res.verdict_ok
    assert not list(tmp_path.rglob("*.xml"))  # the report never lands in the workspace


# ---- run_evals on REAL components ---------------------------------------------------


def test_run_evals_fake_end_to_end(settings: Settings) -> None:
    names = ["01_fizzbuzz", "03_word_frequency"]
    results = run_evals(settings, tasks_dir=TASKS_DIR, names=names, fake=True)
    assert [r.task for r in results] == names
    assert len({r.eval_run_id for r in results}) == 1
    services = build_services(settings)
    stored = services.store.list_eval_results(results[0].eval_run_id)
    assert [r.id for r in stored] == [r.id for r in results]
    for r in stored:
        assert r.passed and r.hidden_exit == 0 and r.status == "finished"
        assert r.run_id is not None
        assert r.usd == pytest.approx(services.ledger.company_spent(r.run_id)) and r.usd > 0
        events = services.store.events.query(r.run_id)
        calls = [e for e in events if e.type == EventType.LLM_CALL]
        assert r.tokens_in == sum(e.tokens_in for e in calls) > 0
        assert r.tokens_out == sum(e.tokens_out for e in calls) > 0
        assert r.wall_s > 0
        assert r.agents_hired == 0  # the scripted company never sub-hires
        assert r.memos_sent == sum(1 for e in events if e.type == EventType.MEMO_SENT
                                   and e.actor_id not in (OWNER, SYSTEM)) >= 2
        assert r.tester_retries == 0
        # The run used the task's budget as its company cap.
        task = load_task(TASKS_DIR / f"{r.task}.yaml")
        assert services.store.get_run(r.run_id).company_budget_usd == task.budget_usd
        # Hidden tests ran once, after the run ended, and were deleted afterwards.
        hidden = [e for e in events if e.type == EventType.EVAL_HIDDEN_TESTS]
        assert len(hidden) == 1 and hidden[0].payload["exit_code"] == 0
        ended = next(e for e in events if e.type == EventType.RUN_FINISHED)
        assert hidden[0].seq > ended.seq  # type: ignore[operator]
        before_end = [e for e in events if (e.seq or 0) < (ended.seq or 0)]
        assert not any(HIDDEN_DIR_PREFIX in str(e.payload) for e in before_end)
        ws = services.workspaces.get(r.run_id).root
        assert not list(Path(ws).glob(f"{HIDDEN_DIR_PREFIX}*"))


def test_broken_solution_fails_hidden_tests_and_bad_task_records_error(
    settings: Settings, tmp_path: Path
) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    data = yaml.safe_load((TASKS_DIR / "01_fizzbuzz.yaml").read_text(encoding="utf-8"))
    data["name"] = "broken_fizzbuzz"
    data["fake_script"]["files"] = {
        "fizzbuzz.py": "def fizzbuzz(n):\n    return str(n)\n\n\n"
                       "def fizzbuzz_range(n):\n    return [str(i) for i in range(n)]\n",
        "test_fizzbuzz.py": "from fizzbuzz import fizzbuzz\n\n\n"
                            "def test_plain():\n    assert fizzbuzz(1) == '1'\n",
    }
    (tasks_dir / "broken_fizzbuzz.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    (tasks_dir / "malformed.yaml").write_text("name: malformed\nprompt: [", encoding="utf-8")

    results = run_evals(settings, tasks_dir=tasks_dir, fake=True)
    by_task = {r.task: r for r in results}
    broken = by_task["broken_fizzbuzz"]
    assert broken.status == "finished"  # the team's own tests passed...
    assert broken.hidden_exit not in (None, 0) and not broken.passed  # ...the hidden ones not
    bad = by_task["malformed"]
    assert bad.status == "error" and not bad.passed and bad.hidden_exit is None
    stored = build_services(settings).store.list_eval_results(broken.eval_run_id)
    assert {r.task for r in stored} == {"broken_fizzbuzz", "malformed"}


# ---- format_results ----------------------------------------------------------------


def test_format_results_table_and_totals() -> None:
    results = [
        EvalResult(eval_run_id="E1", task="01_fizzbuzz", git_commit="abc1234", passed=True,
                   hidden_exit=0, status="finished", usd=0.1234, tokens_in=1000,
                   tokens_out=500, wall_s=3.21, agents_hired=1, memos_sent=4,
                   tester_retries=0),
        EvalResult(eval_run_id="E1", task="10_config_validator", passed=False,
                   hidden_exit=None, status="error", usd=0.5, tokens_in=10, tokens_out=5,
                   wall_s=12.0, tester_retries=2),
    ]
    out = format_results(results)
    lines = out.splitlines()
    assert lines[0].split() == ["task", "passed", "hidden_exit", "status", "usd", "tokens",
                                "wall_s", "hires", "memos", "retries"]
    assert lines[2].split() == ["01_fizzbuzz", "yes", "0", "finished", "0.1234", "1500",
                                "3.2", "1", "4", "0"]
    assert lines[3].split() == ["10_config_validator", "no", "-", "error", "0.5000", "15",
                                "12.0", "0", "0", "2"]
    # Aligned: every column starts at the same offset on every row.
    assert lines[2].index("yes") == lines[3].index("no") == lines[0].index("passed")
    assert "pass rate: 1/2 (50%)" in out
    assert "total $: 0.6234" in out and "total tokens: 1515" in out
    assert "commit: abc1234" in out
    assert format_results([]) == "No eval results."


# ---- CLI ---------------------------------------------------------------------------


def test_cli_eval_and_eval_results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                   capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("AICORP_HOME", str(tmp_path / "home"))
    code = cli.main(["eval", "--fake", "--task", "02_roman_numerals",
                     "--tasks-dir", str(TASKS_DIR)])
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK, out
    assert "02_roman_numerals" in out and "pass rate: 1/1 (100%)" in out

    assert cli.main(["eval-results"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "02_roman_numerals" in out and "yes" in out

    assert cli.main(["eval", "--fake", "--task", "nope", "--tasks-dir", str(TASKS_DIR)]) \
        == cli.EXIT_FAILED
    assert "unknown eval task" in capsys.readouterr().err
