"""The verified report every project ships (docs/github-integration.md, "Required outputs").

VERIFIED_REPORT.md is written by AI Corp itself (not an agent) into the project folder when
the run ends, from the event log only: what the independent tester actually ran in the
sandbox, with the real exit codes, and what it did not or could not run. It is committed
with the final snapshot, so it is in the GitHub repo next to the code.

Written after the last verdict and merge, so it never changes a tree a verdict is about.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from aicorp.models.events import EventType

_log = logging.getLogger(__name__)

REPORT_FILE = "VERIFIED_REPORT.md"
# Every code project ships a README the tester checks against this rule (word for word).
# Builders get the same text in their rules (runtime/claude_code_builder.py), so they write
# it right the first time instead of losing a tester round to it.
README_CRITERION = ("README.md explains how to run the project: install steps, the environment variables "
                    "it needs (or that it needs none), and the start command")
# A goal that people use by hand gets a UI, not just a library with tests. The CEO plans it
# (roles/ceo.py), builders get UI_RULE in their rules (runtime/claude_code_builder.py and
# the code_company seats), and the tester checks UI_CRITERION at review.
UI_RULE = ("If the owner's goal is something a person uses directly (an app, game, tool, "
           "tracker, dashboard, editor, site or calculator), the project has a user interface "
           "they can open: by default a static index.html at the project root (with its CSS "
           "and JS) that works when opened in a browser with no build step, or, when it needs "
           "a backend, a local web server whose start command README.md gives and that serves "
           "the page. Ship a command-line-only program only when the goal asks for a CLI, "
           "library, API, script or bot.")
UI_CRITERION = ("If the spec describes a user interface, it is built: its page (index.html, or "
                "the page the documented server serves) exists, is wired to the program's "
                "logic, and has the screens and controls the spec names")
_CHECK_LABELS = {
    "build": "Build (compile every Python file)",
    "lint": "Lint (ruff)",
    "team_tests": "The team's own tests",
    "acceptance_visible": "The tester's acceptance tests",
    "acceptance_hidden": "The tester's hidden acceptance tests",
}
_RUN_WORDS = re.compile(r"\b(install|pip|npm|uv|run|start|python|usage|docker)\b", re.I)


def readme_status(root: Path) -> tuple[bool, str]:
    """(ok, note): README.md exists and reads like it has run steps (a quick heuristic;
    the tester's review checks it properly)."""
    for name in ("README.md", "readme.md", "README.MD", "Readme.md"):
        p = root / name
        if p.is_file():
            text = p.read_text(encoding="utf-8", errors="replace")
            if _RUN_WORDS.search(text):
                return True, f"{name} is present and includes run instructions."
            return False, f"{name} is present but has no visible install or start steps."
    return False, "No README.md: the project does not explain how to run it."


def _sandbox_note(settings: Any, events: list[Any]) -> str:
    return "Checks ran in the project folder on the computer running AI Corp."


def render(services: Any, run_id: str, root: Path) -> str:
    store = services.store
    run = store.get_run(run_id)
    events = store.events.query(run_id)
    verdicts = [e for e in events if e.type == EventType.TEST_VERDICT]
    readme_ok, readme_note = readme_status(root)
    lines = [f"# Verified report: {run.goal}", "",
             f"Run `{run_id}` ended **{run.status}**"
             + (f" ({run.failure_reason})" if getattr(run, "failure_reason", None) else "") + ".",
             "Written by AI Corp from its event log, not by an agent.", ""]
    if not verdicts:
        lines += ["## What was verified", "",
                  "Nothing: the independent tester never ran on this project, so none of "
                  "it is verified.", ""]
    else:
        v = verdicts[-1].payload
        passed = bool(v.get("passed"))
        lines += ["## What the tester ran", "",
                  f"Final verdict: **{'PASSED' if passed else 'FAILED'}** "
                  f"(attempt {v.get('attempt', '?')} of {len(verdicts)} tester runs). "
                  + _sandbox_note(services.settings, events), ""]
        if v.get("kind") == "rubric":
            lines += ["| Rubric item | Score (0-5) |", "|---|---|"]
            for item, score in (v.get("scores") or {}).items():
                lines.append(f"| {item} | {score} |")
        else:
            lines += ["| Check | Exit code | Result |", "|---|---|---|"]
            for name, code in (v.get("checks") or {}).items():
                ok = code == 0
                lines.append(f"| {_CHECK_LABELS.get(name, name)} | {code} | {'pass' if ok else 'FAIL'} |")
            if v.get("test_command"):
                lines += ["", f"Test command: `{v['test_command']}`"]
            lines += ["", f"Review against the acceptance criteria: "
                          f"{'passed' if v.get('review_passed') else 'failed'}."]
        failures = [str(f) for f in (v.get("failures") or [])]
        if failures:
            lines += ["", "Failures reported by the tester:", *[f"- {f}" for f in failures[:20]]]
        lines += [""]
    lines += ["## What was not verified", ""]
    not_run = ["The program was not run end to end as a user would run it: only the checks "
               "listed above were run."]
    if verdicts and verdicts[-1].payload.get("kind") != "rubric":
        v = verdicts[-1].payload
        if "lint" not in (v.get("checks") or {}):
            not_run.append("Lint was not run (ruff was not available in the sandbox).")
        if "acceptance_hidden" in (v.get("checks") or {}) and not v.get("hidden_isolated", True):
            not_run.append("The hidden acceptance tests could not be isolated from the team's code.")
    lines += [f"- {n}" for n in not_run] + ["", "## README", "", readme_note, ""]
    return "\n".join(lines)


def write_verified_report(services: Any, run_id: str) -> Path | None:
    """Write VERIFIED_REPORT.md into the project folder. Never raises."""
    try:
        ws = services.workspaces.get(run_id)
        path = Path(ws.root) / REPORT_FILE
        path.write_text(render(services, run_id, Path(ws.root)), encoding="utf-8")
        return path
    except Exception:  # noqa: BLE001 - a report must never break the end of a run
        _log.warning("verified report failed for run %s", run_id, exc_info=True)
        return None
