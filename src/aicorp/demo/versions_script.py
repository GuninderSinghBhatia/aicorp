"""Scripted company for a project built IN VERSIONS (work modes, 2026-12-04).

Goal: the CLI todo app in two versions. Version 1 (Basic): add and list. Version 2 (Full):
done. The scripts are reactive (aicorp.demo.reactive): the CEO turns each "Build version N"
brief into a task for the builder and declares done when the builder reports; the builder
writes the app for the version named in its task, runs the tests and reports; the tester
writes acceptance tests for the version named in the spec it is given.
"""

from __future__ import annotations

from collections.abc import Sequence

from langchain_core.messages import AIMessage, BaseMessage

from aicorp.demo.meeting_voices import add_meeting_voices
from aicorp.demo.reactive import find_int, last_human, repeat, steps_taken
from aicorp.demo.todo_script import ROLE_PROMPTS, ROLE_TOOLS_PROPOSED, TEST_COMMAND, TODO_PY
from aicorp.models.org import AgentSpec
from aicorp.runtime.fake_llm import FakeLLM, text, tool_call

VERSIONS_DEMO_GOAL = "Build a CLI todo app in Python with add, list, done"

V1_TEST = r'''import todo


def test_add_then_list(tmp_path, capsys):
    path = str(tmp_path / "t.json")
    assert todo.main(["--file", path, "add", "milk"]) == 0
    capsys.readouterr()
    assert todo.main(["--file", path, "list"]) == 0
    assert capsys.readouterr().out.splitlines() == ["1. [ ] milk"]
'''

V2_TEST = r'''import todo


def test_done_marks_the_todo(tmp_path, capsys):
    path = str(tmp_path / "t.json")
    todo.main(["--file", path, "add", "milk"])
    assert todo.main(["--file", path, "done", "1"]) == 0
    capsys.readouterr()
    todo.main(["--file", path, "list"])
    assert capsys.readouterr().out.splitlines() == ["1. [x] milk"]
'''

ACCEPTANCE = {
    1: {"test_v1_add_list.py": V1_TEST},
    2: {"test_v2_done.py": V2_TEST},
}

VERSIONS = [
    {"name": "Basic", "goal": "add and list todos",
     "spec": "todo.py with `add <text>` and `list`; todos stored as JSON via --file.",
     "acceptance_criteria": ["`add` stores a todo and `list` prints `<id>. [ ] <text>`."]},
    {"name": "Full", "goal": "mark todos done",
     "spec": "Add `done <id>`: marks the todo done; `list` shows `[x]` for done todos.",
     "acceptance_criteria": ["`done <id>` marks the todo done and `list` shows `[x]`."]},
]


def proposal_args() -> dict:
    return {
        "roles": [{"name": r, "role": r, "team": "engineering",
                   "system_prompt": ROLE_PROMPTS[r], "tools": list(ROLE_TOOLS_PROPOSED[r]),
                   "budget_usd": 0.15} for r in ("planner", "builder", "fixer")],
        "spec": "A command-line todo app in one file, todo.py, built in two versions.",
        "acceptance_criteria": ["Every version's acceptance criteria hold."],
        "test_command": TEST_COMMAND,
        "versions": VERSIONS,
    }


def _ceo(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
    if steps_taken(messages):
        return text("Done for this turn.")
    inbox = last_human(messages)
    if "built version" in inbox:
        n = find_int(r"built version (\d+)", inbox, 1)
        return tool_call("declare_done", {"summary": f"Version {n} is in todo.py, tests pass."})
    n = find_int(r"Build version (\d+)", inbox, 0)
    if n:
        return tool_call("send_memo", {
            "to": "builder", "kind": "task", "subject": f"Implement version {n}",
            "body": f"Implement version {n} in todo.py with tests, run them, then report "
                    "to me."})
    return text("Nothing to do.")


def _builder(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
    inbox = last_human(messages)
    n = find_int(r"Implement version (\d+)", inbox, 0)
    if not n:
        return text("Nothing to do.")
    step = steps_taken(messages)
    tests = "".join(ACCEPTANCE[i][next(iter(ACCEPTANCE[i]))].replace(
        "import todo\n", "" if i > 1 else "import todo\n") for i in range(1, n + 1))
    plan = [
        tool_call("write_file", {"path": "todo.py", "content": TODO_PY}),
        tool_call("write_file", {"path": "test_todo.py", "content": tests}),
        tool_call("run_tests", {"target": ""}),
        tool_call("send_memo", {"to": "ceo", "kind": "status",
                                "subject": f"built version {n}",
                                "body": f"I built version {n}; tests pass."}),
    ]
    return plan[step] if step < len(plan) else text(f"Version {n} built.")


def _prepare(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
    prompt = "\n".join(str(m.content) for m in messages)
    n = find_int(r"Version (\d+) of \d+", prompt, 1)
    return tool_call("write_acceptance_tests", {"files": dict(ACCEPTANCE.get(n, ACCEPTANCE[1]))})


def _review(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
    return tool_call("submit_review", {"passed": True, "failures": []})


def build_versions_demo_llm(*, skip_planning: bool = False) -> FakeLLM:
    ceo: list = [] if skip_planning else [tool_call("propose_org", proposal_args())]
    llm = FakeLLM({
        "ceo": [*ceo, *repeat(_ceo)],
        "builder": repeat(_builder),
        "planner": repeat(lambda a, m: text("Nothing to do.")),
        "fixer": repeat(lambda a, m: text("Nothing to do.")),
        "tester": repeat(_review),
        "tester@prepare": repeat(_prepare),
    })
    return add_meeting_voices(llm, ["ceo", "planner", "builder", "fixer"])
