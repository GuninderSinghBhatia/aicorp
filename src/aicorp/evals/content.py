"""Content eval tasks (V5 S5): the rubric checks that act as a content task's hidden suite.

A content run is scored twice:
1. inside the run, by the independent rubric tester (roles/tester.py, `test.verdict` with
   kind "rubric"): an LLM's 0-5 scores, pass = every item >= 3 and average >= 3.5;
2. after the run ends, here: every rubric item's deterministic checks (file present,
   phrases, regex, word counts) run against the delivered files. The team never sees them.

A content task passes only when the run finished, the rubric verdict passed AND every
check holds. The second step keeps a lenient (or fooled) LLM scorer from passing a
deliverable that objectively misses an item.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM

if TYPE_CHECKING:
    from aicorp.evals.tasks import EvalTask
    from aicorp.services import Services

MAX_FILE_CHARS = 200_000


@dataclass
class RubricCheckResult:
    """Outcome of a content task's deterministic rubric checks (plus the run's verdict)."""

    items: dict[str, list[str]] = field(default_factory=dict)  # item -> failed checks
    verdict_passed: bool = False  # the run's last rubric test.verdict passed
    verdict_scores: dict[str, int] = field(default_factory=dict)

    @property
    def checks_ok(self) -> bool:
        return bool(self.items) and not any(self.items.values())

    @property
    def verdict_ok(self) -> bool:
        return self.checks_ok and self.verdict_passed

    @property
    def exit_code(self) -> int:
        """Synthetic, like the rubric tester's: 0 when every check holds, else 1."""
        return 0 if self.checks_ok else 1


def delivered_files(services: Services, run_id: str) -> dict[str, str]:
    """path -> text of every file in the run's workspace."""
    ws = services.workspaces.get(run_id)
    out: dict[str, str] = {}
    for path in ws.list_files():
        try:
            out[path] = ws.read_text(path, max_chars=MAX_FILE_CHARS)
        except Exception:  # noqa: BLE001, S112 - an unreadable file simply fails its checks
            continue
    return out


def last_rubric_verdict(services: Services, run_id: str) -> dict[str, Any] | None:
    verdicts = services.store.events.query(run_id, types=[EventType.TEST_VERDICT])
    rubric = [e.payload for e in verdicts if e.payload.get("kind") == "rubric"]
    return rubric[-1] if rubric else None


def run_rubric_checks(services: Services, run_id: str, task: EvalTask) -> RubricCheckResult:
    """Run the task's rubric checks on the delivered files, read the run's rubric verdict
    and log one eval.hidden_tests event (kind "rubric_checks")."""
    files = delivered_files(services, run_id)
    verdict = last_rubric_verdict(services, run_id)
    result = RubricCheckResult(
        items=task.rubric_failures(files),
        verdict_passed=bool(verdict and verdict.get("passed") is True),
        verdict_scores={str(k): int(v) for k, v in ((verdict or {}).get("scores") or {}).items()
                        if isinstance(v, int) and not isinstance(v, bool)},
    )
    services.store.events.emit(
        run_id, EventType.EVAL_HIDDEN_TESTS, SYSTEM,
        payload={"tool": "eval_rubric_checks", "kind": "rubric_checks", "task": task.name,
                 "ok": result.verdict_ok, "checks_ok": result.checks_ok,
                 "verdict_passed": result.verdict_passed, "exit_code": result.exit_code,
                 "failed_items": {k: v for k, v in result.items.items() if v},
                 "items": len(result.items), "agent_name": "evals"},
    )
    return result
