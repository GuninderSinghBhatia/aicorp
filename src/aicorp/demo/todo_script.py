"""Scripted company for the V1 demo goal "Build a CLI todo app in Python with add, list, done".

`build_demo_llm()` returns a FakeLLM whose scripts (keyed by agent NAME) play a whole
company: the CEO plans and delegates, the planner writes SPEC.md, the builder writes a
real working todo app plus real pytest tests and runs them, and the tester approves.
The tester's verdict still comes from REALLY running the test command in the workspace.

Tool argument names follow the FROZEN list in aicorp.tools.base.
"""

from __future__ import annotations

from aicorp.demo.meeting_voices import add_meeting_voices
from aicorp.runtime.fake_llm import FakeLLM, ScriptItem, text, tool_call

DEMO_GOAL = "Build a CLI todo app in Python with add, list, done"

TEST_COMMAND = "python -m pytest -q -p no:cacheprovider"

SPEC = (
    "A command-line todo app in one Python file, todo.py, using only the standard library "
    "(argparse, json). Commands: `python todo.py add <text>` adds a todo and prints its id; "
    "`python todo.py list` prints every todo as `<id>. [ ] <text>` or `<id>. [x] <text>` "
    "(or `No todos yet.` when empty); `python todo.py done <id>` marks a todo done. Todos are "
    "stored as JSON in the file given by `--file`, else the TODO_FILE environment variable, "
    "else todos.json in the current directory. Ids start at 1 and increase. Errors (empty "
    "text, unknown id) print a message to stderr and exit with code 1. Tests live in "
    "test_todo.py and run with pytest."
)

ACCEPTANCE_CRITERIA = [
    "`add` stores a new todo with the next id and prints it.",
    "`list` shows every todo with its id, text and done mark.",
    "`done <id>` marks the todo done; an unknown id exits with code 1.",
    "Todos persist as JSON in the file chosen by --file or TODO_FILE.",
    "test_todo.py covers add, list and done, and the test command exits 0.",
]

SPEC_MD = r'''# SPEC: CLI todo app

## Goal
A small command-line todo app in Python with three commands: add, list, done.

## Files
- `todo.py`: the app (standard library only: argparse, json, os, pathlib).
- `test_todo.py`: pytest tests for the app.

## Commands
| Command | Behaviour |
|---|---|
| `python todo.py add <text>` | Append a todo with the next id (starting at 1). Print `Added <id>: <text>`. |
| `python todo.py list` | Print each todo as `<id>. [ ] <text>` (open) or `<id>. [x] <text>` (done). Print `No todos yet.` when empty. |
| `python todo.py done <id>` | Mark the todo done. Print `Done <id>: <text>`. |

## Storage
JSON list of `{"id": int, "text": str, "done": bool}` in the file given by `--file`,
else the `TODO_FILE` environment variable, else `todos.json` in the current directory.

## Errors
Empty text or an unknown id: message on stderr, exit code 1.

## Acceptance criteria
1. `add` stores a new todo with the next id and prints it.
2. `list` shows every todo with its id, text and done mark.
3. `done <id>` marks the todo done; an unknown id exits with code 1.
4. Todos persist as JSON in the file chosen by `--file` or `TODO_FILE`.
5. `test_todo.py` covers add, list and done, and `python -m pytest -q` exits 0.
'''

TODO_PY = r'''"""A tiny command-line todo app: add, list, done.

Todos are stored as JSON. The file is chosen by --file, else the TODO_FILE environment
variable, else todos.json in the current directory.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

DEFAULT_FILE = "todos.json"


def store_path(cli_value: str | None = None) -> Path:
    """Where todos live: --file, else TODO_FILE, else ./todos.json."""
    return Path(cli_value or os.environ.get("TODO_FILE") or DEFAULT_FILE)


def load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def save(path: Path, todos: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(todos, indent=2), encoding="utf-8")


def add(path: Path, text: str) -> dict:
    text = text.strip()
    if not text:
        raise ValueError("todo text must not be empty")
    todos = load(path)
    item = {"id": max((t["id"] for t in todos), default=0) + 1, "text": text, "done": False}
    todos.append(item)
    save(path, todos)
    return item


def mark_done(path: Path, todo_id: int) -> dict:
    todos = load(path)
    for item in todos:
        if item["id"] == todo_id:
            item["done"] = True
            save(path, todos)
            return item
    raise KeyError(todo_id)


def format_todos(todos: list[dict]) -> str:
    if not todos:
        return "No todos yet."
    return "\n".join(
        f"{t['id']}. [{'x' if t['done'] else ' '}] {t['text']}" for t in todos
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="todo", description="A tiny todo list.")
    parser.add_argument("--file", default=None, help="JSON file to store todos in")
    sub = parser.add_subparsers(dest="command", required=True)
    add_cmd = sub.add_parser("add", help="add a todo")
    add_cmd.add_argument("text", nargs="+")
    sub.add_parser("list", help="list todos")
    done_cmd = sub.add_parser("done", help="mark a todo done")
    done_cmd.add_argument("id", type=int)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    path = store_path(args.file)
    if args.command == "add":
        try:
            item = add(path, " ".join(args.text))
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"Added {item['id']}: {item['text']}")
    elif args.command == "list":
        print(format_todos(load(path)))
    else:
        try:
            item = mark_done(path, args.id)
        except KeyError:
            print(f"error: no todo with id {args.id}", file=sys.stderr)
            return 1
        print(f"Done {item['id']}: {item['text']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

TEST_TODO_PY = r'''"""Tests for todo.py (add, list, done, storage, errors)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import todo

APP = Path(__file__).resolve().parent / "todo.py"


def test_add_assigns_increasing_ids(tmp_path):
    path = tmp_path / "todos.json"
    assert todo.add(path, "buy milk")["id"] == 1
    assert todo.add(path, "walk dog")["id"] == 2
    assert [t["text"] for t in todo.load(path)] == ["buy milk", "walk dog"]


def test_add_rejects_empty_text(tmp_path):
    path = tmp_path / "todos.json"
    try:
        todo.add(path, "   ")
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError")
    assert not path.exists()


def test_list_shows_done_marks(tmp_path, capsys):
    path = tmp_path / "todos.json"
    assert todo.main(["--file", str(path), "list"]) == 0
    assert capsys.readouterr().out.strip() == "No todos yet."
    todo.main(["--file", str(path), "add", "buy", "milk"])
    todo.main(["--file", str(path), "add", "walk dog"])
    todo.main(["--file", str(path), "done", "1"])
    capsys.readouterr()
    assert todo.main(["--file", str(path), "list"]) == 0
    assert capsys.readouterr().out.splitlines() == ["1. [x] buy milk", "2. [ ] walk dog"]


def test_done_marks_and_persists_json(tmp_path):
    path = tmp_path / "todos.json"
    todo.add(path, "write tests")
    todo.mark_done(path, 1)
    assert json.loads(path.read_text(encoding="utf-8")) == [
        {"id": 1, "text": "write tests", "done": True}
    ]


def test_done_unknown_id_exits_1(tmp_path, capsys):
    path = tmp_path / "todos.json"
    assert todo.main(["--file", str(path), "done", "7"]) == 1
    assert "no todo with id 7" in capsys.readouterr().err


def test_todo_file_env_var(tmp_path, monkeypatch):
    path = tmp_path / "env.json"
    monkeypatch.setenv("TODO_FILE", str(path))
    assert todo.main(["add", "from env"]) == 0
    assert todo.load(path)[0]["text"] == "from env"


def test_cli_end_to_end(tmp_path):
    path = str(tmp_path / "todos.json")

    def run(*args):
        return subprocess.run(
            [sys.executable, str(APP), "--file", path, *args],
            capture_output=True, text=True, check=True,
        ).stdout

    assert run("add", "ship it") == "Added 1: ship it\n"
    assert run("done", "1") == "Done 1: ship it\n"
    assert run("list") == "1. [x] ship it\n"
'''

# The independent tester's acceptance suite, written from the frozen spec right after
# approval (tester@prepare). Two files, so the visible and the hidden subset each get one.
ACCEPTANCE_TESTS = {
    "test_todo_store.py": r"""import json

import todo


def test_add_and_load(tmp_path):
    path = tmp_path / "t.json"
    assert todo.add(path, "a")["id"] == 1
    assert todo.add(path, "b")["id"] == 2
    assert [t["text"] for t in todo.load(path)] == ["a", "b"]


def test_mark_done_persists(tmp_path):
    path = tmp_path / "t.json"
    todo.add(path, "x")
    todo.mark_done(path, 1)
    assert json.loads(path.read_text(encoding="utf-8"))[0]["done"] is True
""",
    "test_todo_cli.py": r"""import todo


def test_cli_add_done_list(tmp_path, capsys):
    path = str(tmp_path / "t.json")
    assert todo.main(["--file", path, "add", "ship", "it"]) == 0
    assert todo.main(["--file", path, "done", "1"]) == 0
    capsys.readouterr()
    assert todo.main(["--file", path, "list"]) == 0
    assert capsys.readouterr().out.splitlines() == ["1. [x] ship it"]


def test_cli_unknown_id_exits_1(tmp_path):
    assert todo.main(["--file", str(tmp_path / "t.json"), "done", "9"]) == 1
""",
}

ROLE_PROMPTS = {
    "planner": "You are the planner. Turn the CEO's brief into SPEC.md, then hand a task "
    "memo to the builder.",
    "builder": "You are the builder. Implement SPEC.md with tests, run them, and report "
    "status to the CEO.",
    "fixer": "You are the fixer. When tests fail, find the bug, fix it and re-run the tests.",
}

ROLE_TOOLS_PROPOSED = {
    "planner": ["send_memo", "read_file", "write_file", "list_files"],
    "builder": ["send_memo", "read_file", "write_file", "list_files", "run_shell", "run_tests"],
    "fixer": ["send_memo", "read_file", "write_file", "list_files", "run_shell", "run_tests"],
}


def proposal_args() -> dict:
    """Arguments of the CEO's propose_org call (OrgProposal fields)."""
    return {
        "roles": [
            {
                "name": role,
                "role": role,
                "team": "engineering",
                "system_prompt": ROLE_PROMPTS[role],
                "tools": list(ROLE_TOOLS_PROPOSED[role]),
                "budget_usd": 0.15,
            }
            for role in ("planner", "builder", "fixer")
        ],
        "spec": SPEC,
        "acceptance_criteria": list(ACCEPTANCE_CRITERIA),
        "test_command": TEST_COMMAND,
    }


def build_demo_llm(*, skip_planning: bool = False) -> FakeLLM:
    """FakeLLM scripting the whole demo company, keyed by agent NAME.

    skip_planning=True drops the CEO's propose_org item: `aicorp approve --fake` runs in a
    fresh process after planning already happened in `aicorp run`.
    """
    ceo: list[ScriptItem] = []
    if not skip_planning:
        ceo.append(tool_call("propose_org", proposal_args()))
    ceo += [
        # First work turn: brief the planner.
        tool_call("send_memo", {
            "to": "planner",
            "kind": "task",
            "subject": "Write SPEC.md for the todo app",
            "body": "Owner approved the plan. Write SPEC.md from the approved spec and "
                    "acceptance criteria, then send the builder a task memo to implement it.",
        }),
        text("Briefed the planner."),
        # Second work turn (after the builder's status memo): hand over to the tester.
        tool_call("declare_done", {
            "summary": "todo.py implements add, list and done with JSON storage; "
                       "test_todo.py passes.",
        }),
        text("Declared the deliverable done."),
    ]
    planner: list[ScriptItem] = [
        tool_call("write_file", {"path": "SPEC.md", "content": SPEC_MD}),
        tool_call("send_memo", {
            "to": "builder",
            "kind": "task",
            "subject": "Implement todo.py per SPEC.md",
            "body": "Implement todo.py and test_todo.py exactly as SPEC.md describes, run "
                    "the tests, then send the CEO a status memo.",
        }),
        text("Spec written and handed to the builder."),
    ]
    builder: list[ScriptItem] = [
        tool_call("write_file", {"path": "todo.py", "content": TODO_PY}),
        tool_call("write_file", {"path": "test_todo.py", "content": TEST_TODO_PY}),
        tool_call("run_tests", {"target": ""}),
        tool_call("send_memo", {
            "to": "ceo",
            "kind": "status",
            "subject": "todo app built, tests pass",
            "body": "todo.py (add, list, done; JSON storage via --file or TODO_FILE) and "
                    "test_todo.py are in the workspace. The test command exits 0.",
        }),
        text("Built the app and reported to the CEO."),
    ]
    tester: list[ScriptItem] = [
        tool_call("submit_review", {"passed": True, "failures": []}),
    ]
    llm = FakeLLM({"ceo": ceo, "planner": planner, "builder": builder, "tester": tester,
                   "tester@prepare": [tool_call("write_acceptance_tests",
                                                {"files": dict(ACCEPTANCE_TESTS)})]})
    return add_meeting_voices(llm, ["ceo", "planner", "builder"])
