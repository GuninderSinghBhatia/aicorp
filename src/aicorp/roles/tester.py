"""Independent tester (basic V1). S4 Roles implements. Part C 2.9.

Signature FROZEN (runtime's tester_branch calls it).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from aicorp.models.run import Verdict

if TYPE_CHECKING:
    from aicorp.services import Services


def run_tester(services: "Services", run_id: str) -> Verdict:
    """1. attempt = store.increment_tester_attempts; emit test.started (actor tester).
    2. Deterministic first: run run.approved_proposal.test_command in the workspace via
       tools/test_runner, record the REAL exit code and output tail.
    3. Then one LLM review (runtime.llm.governed_call as the tester agent) against the
       acceptance criteria, given the spec, criteria, test output and workspace files
       (contents capped). The tester answers via a private `submit_review` tool
       {passed: bool, failures: list[str]}. The tester never sees team memos.
    4. passed = exit_code == 0 and review_passed.
    5. Emit test.verdict (actor tester, payload = Verdict.model_dump()). Send a "review"
       memo from the tester to the CEO with the result and failures.
    Halted / TurnAborted from the gate propagate to the caller.
    """
    raise NotImplementedError("S4")
