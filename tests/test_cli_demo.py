"""The scripted demo company (aicorp.demo): script shape, frozen tool args, and the
embedded todo app really passing its own tests."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from aicorp.demo import DEMO_GOAL, build_demo_llm
from aicorp.demo.todo_script import SPEC_MD, TEST_TODO_PY, TODO_PY
from aicorp.models.memos import MEMO_KINDS
from aicorp.models.org import OrgProposal
from aicorp.tools.base import ROLE_TOOLS, TOOL_NAMES

# FROZEN argument names from aicorp.tools.base (required, optional).
FROZEN_ARGS: dict[str, tuple[set[str], set[str]]] = {
    "send_memo": ({"to", "kind", "subject", "body"}, {"artifact_refs", "requires_response"}),
    "read_file": ({"path"}, set()),
    "write_file": ({"path", "content"}, set()),
    "list_files": (set(), set()),
    "run_shell": ({"cmd"}, {"timeout"}),
    "run_tests": (set(), {"target"}),
    "declare_done": ({"summary"}, set()),
    "submit_review": ({"passed"}, {"failures"}),
}


def _calls(item) -> list[dict]:
    return list(item.tool_calls)


def test_goal_text() -> None:
    assert DEMO_GOAL == "Build a CLI todo app in Python with add, list, done"


def test_ceo_proposal_is_a_valid_org() -> None:
    llm = build_demo_llm()
    first = _calls(llm.scripts["ceo"][0])
    assert [c["name"] for c in first] == ["propose_org"]
    proposal = OrgProposal.model_validate(first[0]["args"])
    assert [(r.name, r.role) for r in proposal.roles] == [
        ("planner", "planner"), ("builder", "builder"), ("fixer", "fixer")]
    for r in proposal.roles:
        assert set(r.tools) <= set(ROLE_TOOLS[r.role])
    assert proposal.acceptance_criteria and proposal.spec
    assert proposal.test_command.startswith("python -m pytest")


def test_skip_planning_drops_only_propose_org() -> None:
    full, skipped = build_demo_llm(), build_demo_llm(skip_planning=True)
    assert len(skipped.scripts["ceo"]) == len(full.scripts["ceo"]) - 1
    assert all(c["name"] != "propose_org" for item in skipped.scripts["ceo"] for c in _calls(item))
    for name in ("planner", "builder", "tester"):
        assert len(skipped.scripts[name]) == len(full.scripts[name])


def _main_scripts(llm: object) -> dict:
    return {k: v for k, v in llm.scripts.items() if "@" not in k}  # type: ignore[attr-defined]


def test_scripts_use_frozen_tool_args_and_end_turns_with_text() -> None:
    llm = build_demo_llm(skip_planning=True)
    main = _main_scripts(llm)
    assert set(main) == {"ceo", "planner", "builder", "tester"}
    # V3: meeting speech is scripted under side identities, never in the main scripts
    # and the tester's acceptance suite under tester@prepare (V3 fix: a code verdict needs one)
    assert set(llm.scripts) - set(main) == {"ceo@meeting", "planner@meeting", "builder@meeting",
                                            "tester@prepare"}
    prep = _calls(llm.scripts["tester@prepare"][0])[0]
    assert prep["name"] == "write_acceptance_tests" and len(prep["args"]["files"]) == 2
    for name, items in main.items():
        for item in items:
            for call in _calls(item):
                required, optional = FROZEN_ARGS[call["name"]]
                keys = set(call["args"])
                assert required <= keys <= required | optional, (name, call["name"], keys)
                if call["name"] == "send_memo":
                    assert call["args"]["kind"] in MEMO_KINDS
                if call["name"] in TOOL_NAMES and name != "tester":
                    assert call["name"] in ROLE_TOOLS[name], (name, call["name"])
        if name != "tester":
            assert items[-1].tool_calls == [] and items[-1].content, name
    ceo = [c["name"] for item in llm.scripts["ceo"] for c in _calls(item)]
    assert ceo == ["send_memo", "declare_done"]
    review = _calls(llm.scripts["tester"][0])[0]
    assert review["name"] == "submit_review" and review["args"] == {"passed": True, "failures": []}


def test_memo_routing() -> None:
    llm = build_demo_llm(skip_planning=True)
    memos = {name: [c["args"]["to"] for item in items for c in _calls(item) if c["name"] == "send_memo"]
             for name, items in _main_scripts(llm).items()}
    # ceo -> planner -> builder -> ceo; nobody else wakes the CEO before the build is done
    assert memos == {"ceo": ["planner"], "planner": ["builder"], "builder": ["ceo"], "tester": []}


def test_embedded_todo_app_passes_its_tests(tmp_path: Path) -> None:
    (tmp_path / "todo.py").write_text(TODO_PY, encoding="utf-8")
    (tmp_path / "test_todo.py").write_text(TEST_TODO_PY, encoding="utf-8")
    (tmp_path / "SPEC.md").write_text(SPEC_MD, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "7 passed" in proc.stdout

    def todo(*args: str) -> str:
        return subprocess.run(
            [sys.executable, "todo.py", "--file", "t.json", *args],
            cwd=tmp_path, capture_output=True, text=True, check=True,
        ).stdout

    todo("add", "buy", "milk")
    todo("add", "walk dog")
    todo("done", "2")
    assert todo("list").splitlines() == ["1. [ ] buy milk", "2. [x] walk dog"]
