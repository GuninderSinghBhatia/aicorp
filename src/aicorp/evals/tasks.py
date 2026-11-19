"""Golden eval tasks (evals/tasks/<name>.yaml) and their scripted fake companies. Part C 2.17.

Two kinds of task share one file format.

A CODE task (kind: code, the default):

    name: 01_fizzbuzz              # must match the file name
    difficulty: easy               # easy | medium | hard
    prompt: "Build ..."            # the goal handed to the CEO; states exact module/function names
    budget_usd: 0.5                # company cap for the run
    hidden_tests:                  # path -> pytest file; run only AFTER the run ends
      test_hidden_fizzbuzz.py: |
        ...
    fake_script:                   # optional; used by `aicorp eval --fake`
      summary: "one line for the CEO's declare_done"
      files:                       # the builder writes these (solution + its own tests)
        fizzbuzz.py: |
          ...

A CONTENT task (kind: content, V5) runs on the content_studio template and is scored by
the rubric tester. Each rubric item carries deterministic `checks` against the delivered
markdown files; they are the content task's hidden suite (the team never sees them):

    name: c01_match_preview
    kind: content
    difficulty: easy
    prompt: "Write ..."
    budget_usd: 1.0
    rubric:
      - item: "Hook in the first line."             # what the rubric tester scores 0-5
        checks:
          - {file: preview.md, regex: "^\\*\\*Hook", min_words: 80, max_words: 250,
             contains: ["xG"]}
    fake_script: {summary: ..., files: {preview.md: ...}}

`build_fake_llm(task)` turns fake_script into a FakeLLM that plays a whole small company.
Code: CEO propose_org + task memo to the builder, builder write_file each file +
run_tests + status memo, CEO declare_done, tester submit_review. Content: the same with one
script_writer seat, and a rule-based rubric tester that reads the workspace digest it is
given and scores each item 5 when the item's checks pass, else 1. Verdicts still come from
REALLY running the tests (code) or the checks (content).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Literal

import yaml
from langchain_core.messages import AIMessage, BaseMessage
from pydantic import BaseModel, Field, field_validator, model_validator

from aicorp.errors import AicorpError
from aicorp.models.org import AgentSpec
from aicorp.runtime.fake_llm import FakeLLM, ScriptItem, text, tool_call

TEST_COMMAND = "python -m pytest -q -p no:cacheprovider"
BUILDER_TOOLS = ["send_memo", "read_file", "write_file", "list_files", "run_shell", "run_tests"]
# Share of the company cap the scripted CEO proposes for its single builder.
BUILDER_BUDGET_SHARE = 0.4

CONTENT_TEMPLATE = "content_studio"
WRITER_NAME = "script_writer"  # the one content seat the scripted CEO proposes
WRITER_TOOLS = ["send_memo", "read_file", "write_file", "list_files"]
SUBMIT_SCORES_TOOL = "submit_scores"  # the rubric tester's private tool (roles/tester.py)
SCORE_PASS = 5
SCORE_FAIL = 1

Difficulty = Literal["easy", "medium", "hard"]
TaskKind = Literal["code", "content"]


class FakeScript(BaseModel):
    summary: str = "Built the requested module with tests; the test command exits 0."
    files: dict[str, str] = Field(min_length=1)


def _safe_rel_path(path: str) -> str:
    p = PurePosixPath(path.replace("\\", "/"))
    if p.is_absolute() or not p.parts or ".." in p.parts or ":" in path:
        raise ValueError(f"path must be relative and inside the workspace: {path!r}")
    return str(p)


class RubricCheck(BaseModel):
    """One deterministic check of one delivered file. Every given condition must hold."""

    file: str
    contains: list[str] = Field(default_factory=list)  # case-insensitive substrings
    regex: str | None = None  # re.search with IGNORECASE | MULTILINE
    min_words: int | None = Field(default=None, ge=0)
    max_words: int | None = Field(default=None, ge=0)

    @field_validator("file")
    @classmethod
    def _rel(cls, v: str) -> str:
        return _safe_rel_path(v)

    @field_validator("regex")
    @classmethod
    def _compiles(cls, v: str | None) -> str | None:
        if v is not None:
            re.compile(v)
        return v

    def failures(self, files: dict[str, str]) -> list[str]:
        """Why this check fails on `files` (path -> text); [] when it holds."""
        if self.file not in files:
            return [f"{self.file}: missing"]
        body = files[self.file]
        out = [f"{self.file}: does not mention {s!r}" for s in self.contains
               if s.lower() not in body.lower()]
        if self.regex is not None and not re.search(self.regex, body,
                                                    re.IGNORECASE | re.MULTILINE):
            out.append(f"{self.file}: does not match /{self.regex}/")
        words = len(body.split())
        if self.min_words is not None and words < self.min_words:
            out.append(f"{self.file}: {words} words < {self.min_words}")
        if self.max_words is not None and words > self.max_words:
            out.append(f"{self.file}: {words} words > {self.max_words}")
        return out


class RubricItem(BaseModel):
    item: str = Field(min_length=1)
    checks: list[RubricCheck] = Field(min_length=1)

    def failures(self, files: dict[str, str]) -> list[str]:
        return [f for c in self.checks for f in c.failures(files)]


class EvalTask(BaseModel):
    name: str
    kind: TaskKind = "code"
    difficulty: Difficulty
    prompt: str
    budget_usd: float = Field(gt=0)
    hidden_tests: dict[str, str] = Field(default_factory=dict)
    rubric: list[RubricItem] = Field(default_factory=list)
    fake_script: FakeScript | None = None

    @field_validator("hidden_tests")
    @classmethod
    def _plain_test_files(cls, v: dict[str, str]) -> dict[str, str]:
        for path in v:
            p = Path(path)
            if p.is_absolute() or ".." in p.parts or p.suffix != ".py":
                raise ValueError(f"hidden test path must be a relative .py path: {path!r}")
        return v

    @model_validator(mode="after")
    def _kind_fields(self) -> EvalTask:
        if self.kind == "code":
            if not self.hidden_tests:
                raise ValueError("a code task needs hidden_tests")
            if self.rubric:
                raise ValueError("a code task has no rubric")
        else:
            if not self.rubric:
                raise ValueError("a content task needs a rubric")
            if self.hidden_tests:
                raise ValueError("a content task has no hidden_tests (use rubric checks)")
        return self

    def rubric_failures(self, files: dict[str, str]) -> dict[str, list[str]]:
        """Content tasks: rubric item -> failed checks against `files` (path -> text)."""
        return {r.item: r.failures(files) for r in self.rubric}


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
    """The scripted CEO's propose_org arguments. Code: one builder, spec = the task
    prompt. Content: one script_writer seat and the task's rubric items."""
    if task.kind == "content":
        return {
            "roles": [{
                "name": WRITER_NAME,
                "role": WRITER_NAME,
                "team": "content",
                "system_prompt": "You are the writer. Write every deliverable the spec asks "
                                 "for as markdown files and report status to the CEO.",
                "tools": list(WRITER_TOOLS),
                "budget_usd": round(task.budget_usd * BUILDER_BUDGET_SHARE, 4),
            }],
            "spec": task.prompt.strip(),
            "acceptance_criteria": [
                "Every deliverable named in the spec exists as a markdown file.",
                "The deliverables meet every rubric item.",
            ],
            "rubric": [r.item for r in task.rubric],
        }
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


# ---- content: the rubric tester's view of the workspace ---------------------------------

_DIGEST_BLOCK = re.compile(
    r"<<<UNTRUSTED workspace files>>>\n(.*?)\n<<<END UNTRUSTED workspace files>>>", re.DOTALL)
_DIGEST_FILE = re.compile(r"^--- (.+)$", re.MULTILINE)


def parse_files_digest(messages: Sequence[BaseMessage]) -> dict[str, str]:
    """path -> text of the workspace digest the rubric tester is shown (roles/tester.py
    `_files_digest` inside an untrusted block). Files shown as "(not shown, size limit)"
    have no body and are left out."""
    for m in reversed(list(messages)):
        content = m.content if isinstance(m.content, str) else str(m.content)
        block = _DIGEST_BLOCK.search(content)
        if block is None:
            continue
        body = block.group(1)
        heads = list(_DIGEST_FILE.finditer(body))
        files: dict[str, str] = {}
        for i, h in enumerate(heads):
            name = h.group(1)
            if name.endswith(" (not shown, size limit)"):
                continue
            end = heads[i + 1].start() - 1 if i + 1 < len(heads) else len(body)
            files[name] = body[h.end() + 1:end] if h.end() < len(body) else ""
        return files
    return {}


def rubric_scorer(task: EvalTask) -> ScriptItem:
    """A rule-based stand-in for the rubric tester's LLM call: score each rubric item
    SCORE_PASS when its checks hold on the files it was shown, else SCORE_FAIL."""

    def score(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
        files = parse_files_digest(messages)
        scores, failures = [], []
        for i, item in enumerate(task.rubric):
            problems = item.failures(files)
            scores.append({"item": i + 1, "score": SCORE_FAIL if problems else SCORE_PASS,
                           "note": "; ".join(problems) or "meets the item"})
            failures += [f"item {i + 1}: {p}" for p in problems]
        return tool_call(SUBMIT_SCORES_TOOL, {"scores": scores, "failures": failures})

    return score


def build_fake_llm(task: EvalTask) -> FakeLLM:
    """FakeLLM scripting a whole company for `task` (keyed by agent NAME)."""
    if task.fake_script is None:
        raise AicorpError(f"eval task {task.name!r} has no fake_script")
    script = task.fake_script
    files = sorted(script.files)
    worker = WRITER_NAME if task.kind == "content" else "builder"
    ceo: list[ScriptItem] = [
        tool_call("propose_org", proposal_args(task)),
        tool_call("send_memo", {
            "to": worker,
            "kind": "task",
            "subject": f"Build {task.name}",
            "body": "Owner approved the plan. Deliver the approved spec"
                    + (" with pytest tests, run them," if task.kind == "code" else ",")
                    + " then send me a status memo.",
        }),
        text(f"Briefed the {worker}."),
        tool_call("declare_done", {"summary": script.summary}),
        text("Declared the deliverable done."),
    ]
    work: list[ScriptItem] = [
        tool_call("write_file", {"path": p, "content": script.files[p]}) for p in files
    ]
    if task.kind == "code":
        work.append(tool_call("run_tests", {"target": ""}))
    work += [
        tool_call("send_memo", {
            "to": "ceo",
            "kind": "status",
            "subject": f"{task.name} delivered",
            "body": f"Wrote {', '.join(files)}."
                    + (" The test command exits 0." if task.kind == "code" else ""),
        }),
        text("Delivered it and reported to the CEO."),
    ]
    tester: list[ScriptItem] = (
        [rubric_scorer(task)] if task.kind == "content"
        else [tool_call("submit_review", {"passed": True, "failures": []})])
    return FakeLLM({"ceo": ceo, worker: work, "tester": tester})
