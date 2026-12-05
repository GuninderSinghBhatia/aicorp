"""Scripted company for a SOFTWARE FACTORY run (docs/software-factory.md).

A tiny notes app in three tasks: T1 sets up the package and its command registry; then T2
(an add command) and T3 (a list command) are built in parallel on their own branches. The
run shows every factory path once:

- builder-2 asks the CEO a question on T3 (a SpecGap) and the CEO answers into the spec;
- the review rejects T2's first version (no docstring); builder-1 fixes it;
- T3 merges first, so T2's merge conflicts in app/registry.py; the fixer resolves it;
- every task is tested, reviewed and merged, then the final test runs on main.

Every script is reactive (aicorp.demo.reactive): it reads its prompt, so it works across
the fresh processes the owner's clicks start.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from langchain_core.messages import AIMessage, BaseMessage, SystemMessage

from aicorp.demo.reactive import inbox_text, last_human, repeat, steps_taken
from aicorp.models.org import AgentSpec
from aicorp.runtime.fake_llm import FakeLLM, text, tool_call

FACTORY_DEMO_GOAL = "A tiny notes app: add a note and list the notes"
TEST_COMMAND = "python -m pytest -q -p no:cacheprovider"
REGISTRY = "app/registry.py"

ADD_V1 = "def add(notes, text):\n    return [*notes, text]\n"
ADD_V2 = ('def add(notes, text):\n    """Return the notes with `text` added at the end."""\n'
          "    return [*notes, text]\n")
LISTING = ('def listing(notes):\n    """One note per line."""\n'
           "    return \"\\n\".join(notes)\n")

# task title -> (files the builder writes, acceptance test body)
TASKS: dict[str, tuple[dict[str, str], str]] = {
    "registry": ({"app/__init__.py": "", REGISTRY: "COMMANDS = []\n"},
                 "from app.registry import COMMANDS\n\n\ndef test_registry():\n"
                 "    assert isinstance(COMMANDS, list)\n"),
    "add command": ({"app/add.py": ADD_V1, REGISTRY: "COMMANDS = ['add']\n"},
                    "from app.add import add\n\n\ndef test_add():\n"
                    "    assert add(['a'], 'b') == ['a', 'b']\n"),
    "list command": ({"app/listing.py": LISTING, REGISTRY: "COMMANDS = ['list']\n"},
                     "from app.listing import listing\n\n\ndef test_listing():\n"
                     "    assert listing(['a', 'b']) == 'a\\nb'\n"),
}
RESOLVED = "COMMANDS = ['add', 'list']\n"
QUESTION = "Should listing() put one note per line?"


def proposal_args() -> dict:
    builder_tools = ["send_memo", "read_file", "write_file", "list_files", "run_shell",
                     "run_tests"]
    return {
        "roles": [
            *({"name": n, "role": "builder", "team": "engineering",
               "system_prompt": "You build the task you are given on its branch, with "
                                "tests, then hand it over with task_done.",
               "tools": builder_tools, "budget_usd": 0.2} for n in ("builder-1", "builder-2")),
            {"name": "fixer", "role": "fixer", "team": "engineering",
             "system_prompt": "You resolve merge conflicts and fix broken tasks.",
             "tools": builder_tools, "budget_usd": 0.1},
        ],
        "spec": "A Python package `app` with a command registry and two commands.",
        "acceptance_criteria": ["Every command module imports and works."],
        "test_command": TEST_COMMAND,
        "tasks": [
            {"title": "registry", "spec": "Create the app package and app/registry.py with "
             "COMMANDS, a list of command names.", "acceptance_criteria": ["COMMANDS is a list"],
             "files": ["app/__init__.py", REGISTRY]},
            {"title": "add command", "spec": "app/add.py: add(notes, text) returns the notes "
             "with text appended; register 'add'.", "acceptance_criteria": ["add works"],
             "depends_on": ["T1"], "files": ["app/add.py"]},
            {"title": "list command", "spec": "app/listing.py: listing(notes) returns the notes "
             "as text; register 'list'.", "acceptance_criteria": ["listing works"],
             "depends_on": ["T1"], "files": ["app/listing.py"]},
        ],
    }


def _title(tid: str, text_: str) -> str | None:
    m = re.search(rf"Task {tid}(?:: | \()([^\n)]+)", text_)
    found = m.group(1).strip().lower() if m else ""
    return next((k for k in TASKS if k in found), None)


def _ceo(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
    inbox = last_human(messages)
    step = steps_taken(messages)
    asked = re.search(r"asks about task (T\d+)", inbox)
    if asked and step == 0:
        return tool_call("answer_question", {
            "task_id": asked.group(1), "answer": "Yes: one note per line, no trailing newline.",
            "update_spec": True})
    return text("Noted. The factory is on it.")


def _handoff(tid: str, files: dict[str, str], summary: str) -> AIMessage:
    return tool_call("task_done", {
        "task_id": tid, "summary": summary, "files_changed": sorted(files),
        "tests_run": [f"{TEST_COMMAND}: passed"], "confidence": "high"})


def _builder(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
    inbox = last_human(messages)
    plan: list[AIMessage] = []
    review = re.search(r"The review of task (T\d+) found problems", inbox)
    if review:  # the review asked for a docstring on add()
        tid = review.group(1)
        files = {"app/add.py": ADD_V2}
        plan += [tool_call("write_file", {"path": p, "content": c}) for p, c in files.items()]
        plan.append(_handoff(tid, files, "add() now has a docstring"))
    else:
        for tid in dict.fromkeys(re.findall(r"Task (T\d+): ", inbox)):
            key = _title(tid, inbox)
            if key is None:
                continue
            files = dict(TASKS[key][0])
            if key == "list command":
                plan.append(tool_call("ask_question", {
                    "task_id": tid, "question": QUESTION, "blocking": False}))
            plan += [tool_call("write_file", {"path": p, "content": c}) for p, c in files.items()]
            plan.append(_handoff(tid, files, f"{key}: {', '.join(sorted(files))}"))
    step = steps_taken(messages)
    return plan[step] if step < len(plan) else text("Handed over.")


def _fixer(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
    inbox = last_human(messages)
    m = re.search(r"Task (T\d+) \([^)]*\) cannot merge", inbox)
    plan: list[AIMessage] = []
    if m:
        plan = [tool_call("write_file", {"path": REGISTRY, "content": RESOLVED}),
                _handoff(m.group(1), {REGISTRY: RESOLVED}, "merged both commands into the "
                         "registry")]
    step = steps_taken(messages)
    return plan[step] if step < len(plan) else text("Nothing to fix.")


def _prepare(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
    prompt = inbox_text(messages)
    head = re.search(r"Task (T\d+): ([^\n]+)", prompt)
    key = next((k for k in TASKS if head and k in head.group(2).lower()), "registry")
    test = TASKS[key][1]
    return tool_call("write_acceptance_tests", {"files": {
        "test_a.py": test, "test_b.py": test.replace("def test_", "def test_b_")}})


def _reviewer(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
    system = next((str(m.content) for m in messages if isinstance(m, SystemMessage)), "")
    prompt = inbox_text(messages)
    style = "Check readability" in system
    if style and "def add(notes, text):" in prompt and '"""' not in prompt.split(
            "def add(notes, text):", 1)[1][:80]:
        return tool_call("submit_code_review", {"approved": False, "comments": [{
            "file": "app/add.py", "line": 1, "severity": "blocker",
            "text": "add() has no docstring; say what it returns."}]})
    return tool_call("submit_code_review", {"approved": True, "comments": []})


def build_factory_demo_llm(*, skip_planning: bool = False) -> FakeLLM:
    ceo: list = [] if skip_planning else [tool_call("propose_org", proposal_args())]
    return FakeLLM({
        "ceo": [*ceo, *repeat(_ceo)],
        "builder": repeat(_builder),
        "fixer": repeat(_fixer),
        "reviewer": repeat(_reviewer),
        "tester": repeat(lambda a, m: tool_call("submit_review",
                                                {"passed": True, "failures": []})),
        "tester@prepare": repeat(_prepare),
    })
