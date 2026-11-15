"""Golden eval tasks (evals/tasks/<name>.yaml) and their scripted fake companies. Part C 2.17.

A task file:

    name: fizzbuzz                 # must match the file name
    prompt: "Build ..."            # the goal handed to the CEO; states exact module/function names
    budget_usd: 0.5                # company cap for the run
    hidden_tests:                  # path -> pytest file; copied in only AFTER the run ends
      test_hidden_fizzbuzz.py: |
        ...
    fake_script:                   # optional; used by `aicorp eval --fake`
      summary: "one line for the CEO's declare_done"
      files:                       # the builder writes these (solution + its own tests)
        fizzbuzz.py: |
          ...
        test_fizzbuzz.py: |
          ...

`build_fake_llm(task)` turns fake_script into a FakeLLM that plays a whole small company:
CEO propose_org + task memo to the builder, builder write_file each file + run_tests +
status memo, CEO declare_done, tester submit_review. Verdicts still come from REALLY
running the tests.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field, field_validator

from aicorp.errors import AicorpError
from aicorp.runtime.fake_llm import FakeLLM, ScriptItem, text, tool_call

TEST_COMMAND = "python -m pytest -q -p no:cacheprovider"
BUILDER_TOOLS = ["send_memo", "read_file", "write_file", "list_files", "run_shell", "run_tests"]
# Share of the company cap the scripted CEO proposes for its single builder.
BUILDER_BUDGET_SHARE = 0.4


class FakeScript(BaseModel):
    summary: str = "Built the requested module with tests; the test command exits 0."
    files: dict[str, str] = Field(min_length=1)


class EvalTask(BaseModel):
    name: str
    prompt: str
    budget_usd: float = Field(gt=0)
    hidden_tests: dict[str, str] = Field(min_length=1)
    fake_script: FakeScript | None = None

    @field_validator("hidden_tests")
    @classmethod
    def _plain_test_files(cls, v: dict[str, str]) -> dict[str, str]:
        for path in v:
            p = Path(path)
            if p.is_absolute() or ".." in p.parts or p.suffix != ".py":
                raise ValueError(f"hidden test path must be a relative .py path: {path!r}")
        return v


def load_task(path: Path) -> EvalTask:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise AicorpError(f"eval task {path.name}: expected a YAML mapping")
    task = EvalTask.model_validate(data)
    if task.name != path.stem:
        raise AicorpError(f"eval task {path.name}: name {task.name!r} must match the file name")
    return task


def task_paths(tasks_dir: Path, names: list[str] | None = None) -> list[Path]:
    """Task files in name order, filtered by `names` (unknown names raise AicorpError)."""
    if not tasks_dir.is_dir():
        raise AicorpError(f"eval tasks dir not found: {tasks_dir}")
    paths = sorted(tasks_dir.glob("*.yaml"))
    if names:
        by_name = {p.stem: p for p in paths}
        unknown = [n for n in names if n not in by_name]
        if unknown:
            raise AicorpError(f"unknown eval task(s): {', '.join(unknown)} "
                              f"(known: {', '.join(sorted(by_name))})")
        paths = [by_name[n] for n in dict.fromkeys(names)]
    return paths


def proposal_args(task: EvalTask) -> dict:
    """The scripted CEO's propose_org arguments: one builder, spec = the task prompt."""
    return {
        "roles": [{
            "name": "builder",
            "role": "builder",
            "team": "engineering",
            "system_prompt": "You are the builder. Implement the spec with tests, run them, "
                             "and report status to the CEO.",
            "tools": list(BUILDER_TOOLS),
            "budget_usd": round(task.budget_usd * BUILDER_BUDGET_SHARE, 4),
        }],
        "spec": task.prompt.strip(),
        "acceptance_criteria": [
            "The public interface named in the spec exists and behaves as described.",
            f"The builder's tests pass: `{TEST_COMMAND}` exits 0.",
        ],
        "test_command": TEST_COMMAND,
    }


def build_fake_llm(task: EvalTask) -> FakeLLM:
    """FakeLLM scripting a whole company for `task` (keyed by agent NAME)."""
    if task.fake_script is None:
        raise AicorpError(f"eval task {task.name!r} has no fake_script")
    script = task.fake_script
    files = sorted(script.files)
    ceo: list[ScriptItem] = [
        tool_call("propose_org", proposal_args(task)),
        tool_call("send_memo", {
            "to": "builder",
            "kind": "task",
            "subject": f"Build {task.name}",
            "body": "Owner approved the plan. Implement the approved spec with pytest "
                    "tests, run them, then send me a status memo.",
        }),
        text("Briefed the builder."),
        tool_call("declare_done", {"summary": script.summary}),
        text("Declared the deliverable done."),
    ]
    builder: list[ScriptItem] = [
        tool_call("write_file", {"path": p, "content": script.files[p]}) for p in files
    ]
    builder += [
        tool_call("run_tests", {"target": ""}),
        tool_call("send_memo", {
            "to": "ceo",
            "kind": "status",
            "subject": f"{task.name} built, tests pass",
            "body": f"Wrote {', '.join(files)}. The test command exits 0.",
        }),
        text("Built it and reported to the CEO."),
    ]
    tester: list[ScriptItem] = [tool_call("submit_review", {"passed": True, "failures": []})]
    return FakeLLM({"ceo": ceo, "builder": builder, "tester": tester})
