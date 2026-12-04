"""Scripted company for a COMPLETE TASKS run (work modes, 2026-12-04).

Three small, separate tasks built by two builders in parallel: slugify, a word counter
and a palindrome check. The palindrome is first built with a bug, so its first test fails,
goes back to the builder, and passes on the second try. Tasks the owner adds later are
built as tiny generic modules. Every script is reactive (aicorp.demo.reactive), so it
works across the fresh processes the owner's clicks start.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from langchain_core.messages import AIMessage, BaseMessage

from aicorp.demo.meeting_voices import add_meeting_voices
from aicorp.demo.reactive import last_human, repeat, steps_taken
from aicorp.models.org import AgentSpec
from aicorp.runtime.fake_llm import FakeLLM, text, tool_call

TASKS_DEMO_GOAL = (
    "Add a slugify(text) function\n"
    "Add a word_count(text) function\n"
    "Add an is_palindrome(text) function"
)
BUILDERS = ("builder-1", "builder-2")

# keyword -> (module, implementation, buggy implementation or None, acceptance test body)
KNOWN: dict[str, tuple[str, str, str | None, str]] = {
    "slugify": ("slug", "import re\n\n\ndef slugify(text):\n    return re.sub(r'[^a-z0-9]+', "
                "'-', text.lower()).strip('-')\n", None,
                "from slug import slugify\n\n\ndef test_slugify():\n    assert slugify('Hello "
                "World!') == 'hello-world'\n"),
    "word_count": ("words", "def word_count(text):\n    return len(text.split())\n", None,
                   "from words import word_count\n\n\ndef test_word_count():\n    assert "
                   "word_count('a b  c') == 3\n"),
    "palindrome": ("palin", "def is_palindrome(text):\n    s = ''.join(c.lower() for c in "
                   "text if c.isalnum())\n    return s == s[::-1]\n",
                   "def is_palindrome(text):\n    return text == text[::-1]\n",
                   "from palin import is_palindrome\n\n\ndef test_palindrome():\n    assert "
                   "is_palindrome('Never odd or even')\n"),
}


def _known(text_: str) -> str | None:
    low = text_.lower().replace(" ", "_")
    return next((k for k in KNOWN if k in low), None)


def _generic(task_id: str) -> tuple[str, str, None, str]:
    mod = f"task_{task_id.lower()}"
    return (mod, "def done():\n    return True\n", None,
            f"from {mod} import done\n\n\ndef test_done():\n    assert done() is True\n")


def proposal_args() -> dict:
    lines = [ln.strip() for ln in TASKS_DEMO_GOAL.splitlines() if ln.strip()]
    return {
        "roles": [{"name": n, "role": "builder", "team": "engineering",
                   "system_prompt": "You are a builder. Build each task you are given with a "
                   "test, then call task_done.",
                   "tools": ["send_memo", "read_file", "write_file", "list_files",
                             "run_shell", "run_tests"], "budget_usd": 0.15}
                  for n in BUILDERS],
        "spec": "Small, separate Python modules in the workspace root, one per task.",
        "acceptance_criteria": ["Each task's module imports cleanly."],
        "tasks": [{"title": ln, "spec": f"{ln} in its own module.",
                   "acceptance_criteria": [ln]} for ln in lines],
    }


def _ceo(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
    inbox = last_human(messages)
    step = steps_taken(messages)
    if "The owner sent new tasks" in inbox:
        if step == 0:
            body = inbox.split("The owner sent new tasks:", 1)[1].split("Put each one", 1)[0]
            lines = [ln.strip("- ").strip() for ln in body.splitlines() if ln.strip()]
            return tool_call("add_tasks", {"tasks": [
                {"title": ln, "spec": ln, "acceptance_criteria": [ln]} for ln in lines]})
        if step == 1:
            added = re.findall(r"T\d+", str(messages[-1].content))
            return _assign(added) if added else text("No tasks added.")
        return text("New tasks assigned.")
    if step:
        return text("Done for this turn.")
    ids = re.findall(r"^- (T\d+):", inbox, re.M)
    return _assign(ids) if ids else text("Nothing to do.")


def _assign(ids: list[str]) -> AIMessage:
    calls = [("assign_task", {"task_id": tid, "agent": BUILDERS[int(tid[1:]) % 2]})
             for tid in ids]
    return tool_call(calls[0][0], calls[0][1], *calls[1:])


def _builder(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
    inbox = last_human(messages)
    todo: list[tuple[str, bool]] = []  # (task id, fixing after a failed test)
    for tid in re.findall(r"Task (T\d+) failed its test", inbox):
        todo.append((tid, True))
    for tid in re.findall(r"Task (T\d+): ", inbox):
        if all(t != tid for t, _ in todo):
            todo.append((tid, False))
    plan: list[AIMessage] = []
    for tid, fixing in todo:
        title = re.search(rf"Task {tid}(?:: | \()([^\n]+)", inbox)
        key = _known(title.group(1) if title else "")
        mod, good, buggy, test = KNOWN[key] if key else _generic(tid)
        code = buggy if (buggy and not fixing) else good
        plan += [
            tool_call("write_file", {"path": f"{mod}.py", "content": code}),
            tool_call("write_file", {"path": f"test_{mod}.py", "content": test}),
            tool_call("task_done", {"task_id": tid, "summary": f"{mod}.py with a test"}),
        ]
    step = steps_taken(messages)
    return plan[step] if step < len(plan) else text("Tasks handed to the tester.")


def _prepare(agent: AgentSpec, messages: Sequence[BaseMessage]) -> AIMessage:
    prompt = "\n".join(str(m.content) for m in messages)
    head = re.search(r"Task (T\d+): ([^\n]+)", prompt)
    tid, title = (head.group(1), head.group(2)) if head else ("T0", "")
    key = _known(title)
    mod, _, _, test = KNOWN[key] if key else _generic(tid)
    return tool_call("write_acceptance_tests", {"files": {
        f"test_{mod}_a.py": test, f"test_{mod}_b.py": test.replace("def test_", "def test_b_")}})


def build_tasks_demo_llm(*, skip_planning: bool = False) -> FakeLLM:
    ceo: list = [] if skip_planning else [tool_call("propose_org", proposal_args())]
    llm = FakeLLM({
        "ceo": [*ceo, *repeat(_ceo)],
        "builder": repeat(_builder),
        "tester": repeat(lambda a, m: tool_call("submit_review",
                                                {"passed": True, "failures": []})),
        "tester@prepare": repeat(_prepare),
    })
    return add_meeting_voices(llm, ["ceo", *BUILDERS])
