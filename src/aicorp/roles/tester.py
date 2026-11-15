"""Independent tester (basic V1). S4 Roles implements. Part C 2.9.

Signature FROZEN (runtime's tester_branch calls it).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field, ValidationError

from aicorp.errors import NotFound
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec
from aicorp.models.run import Verdict
from aicorp.runtime.llm import governed_call
from aicorp.tools.test_runner import run_tests

if TYPE_CHECKING:
    from aicorp.services import Services

SUBMIT_REVIEW_TOOL_NAME = "submit_review"
OUTPUT_TAIL_CHARS = 4_000
FILE_CHARS = 4_000
FILES_TOTAL_CHARS = 30_000


class SubmitReviewArgs(BaseModel):
    passed: bool = Field(description="True only if every acceptance criterion is met.")
    failures: list[str] = Field(default_factory=list, description="One line per problem found.")


def submit_review_tool_schema() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": SUBMIT_REVIEW_TOOL_NAME,
            "description": "Submit your review verdict. Call exactly once.",
            "parameters": SubmitReviewArgs.model_json_schema(),
        },
    }


def _find_role(services: "Services", run_id: str, role: str) -> AgentSpec | None:
    return next((a for a in services.store.list_agents(run_id) if a.role == role), None)


def _files_digest(services: "Services", run_id: str) -> str:
    ws = services.workspaces.get(run_id)
    parts: list[str] = []
    used = 0
    for path in ws.list_files():
        if used >= FILES_TOTAL_CHARS:
            parts.append(f"--- {path} (not shown, size limit)")
            continue
        try:
            body = ws.read_text(path, max_chars=min(FILE_CHARS, FILES_TOTAL_CHARS - used))
        except Exception as e:  # noqa: BLE001 - unreadable files are just noted
            body = f"(unreadable: {e})"
        used += len(body)
        parts.append(f"--- {path}\n{body}")
    return "\n".join(parts) if parts else "(workspace is empty)"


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
    store, settings = services.store, services.settings
    tester = _find_role(services, run_id, "tester")
    if tester is None:
        raise NotFound(f"no tester agent in run {run_id}")
    run = store.get_run(run_id)
    proposal = run.approved_proposal
    if proposal is None:
        raise ValueError(f"run {run_id} has no approved proposal to test against")
    services.gate.check(tester)

    attempt = store.increment_tester_attempts(run_id)
    store.events.emit(run_id, EventType.TEST_STARTED, tester.id,
                      payload={"attempt": attempt, "test_command": proposal.test_command})

    # Deterministic check first: the real exit code of the approved test command.
    ws = services.workspaces.get(run_id)
    result = run_tests(ws, proposal.test_command, "", timeout_s=settings.shell_timeout_s,
                       output_cap=settings.shell_output_cap_chars)
    output_tail = result.output[-OUTPUT_TAIL_CHARS:]

    # Then one LLM review. Only the private submit_review tool is offered; any other tool
    # call is ignored, so the tester cannot write to the workspace or message the team.
    criteria = "\n".join(f"- {c}" for c in proposal.acceptance_criteria)
    messages = [
        SystemMessage(content=(
            f"{tester.system_prompt.strip()}\n\nReview the deliverable against the acceptance "
            "criteria. Call submit_review exactly once: passed=true only if every criterion "
            "is met and the tests passed; list each problem in failures."
        )),
        HumanMessage(content=(
            f"Spec:\n{proposal.spec.strip()}\n\nAcceptance criteria:\n{criteria}\n\n"
            f"Test command: {proposal.test_command}\nExit code: {result.exit_code}"
            f"{' (timed out)' if result.timed_out else ''}\n"
            f"Test output (tail):\n{output_tail}\n\nWorkspace files:\n"
            f"{_files_digest(services, run_id)}"
        )),
    ]
    resp = governed_call(services, tester, messages, [submit_review_tool_schema()])
    review_failures: list[str] = []
    calls = [tc for tc in resp.message.tool_calls if tc.get("name") == SUBMIT_REVIEW_TOOL_NAME]
    if not calls:
        review_passed = False
        review_failures.append("LLM review did not call submit_review; review counted as failed")
    else:
        try:
            review = SubmitReviewArgs.model_validate(calls[0].get("args") or {})
            review_passed = review.passed
            review_failures = list(review.failures)
        except ValidationError as e:
            review_passed = False
            review_failures.append(f"LLM review returned invalid submit_review arguments: {e}")

    failures: list[str] = []
    if result.exit_code != 0:
        why = " (timed out)" if result.timed_out else ""
        failures.append(f"test command exited with code {result.exit_code}{why}")
    failures += review_failures
    verdict = Verdict(
        passed=result.exit_code == 0 and review_passed,
        exit_code=result.exit_code,
        test_command=proposal.test_command,
        output_tail=output_tail,
        review_passed=review_passed,
        failures=failures,
        attempt=attempt,
    )
    store.events.emit(run_id, EventType.TEST_VERDICT, tester.id,
                      payload=verdict.model_dump(mode="json"))

    ceo = _find_role(services, run_id, "ceo")
    if ceo is not None:
        status = "PASSED" if verdict.passed else "FAILED"
        body = f"Exit code {verdict.exit_code}; review {'passed' if review_passed else 'failed'}."
        if failures:
            body += "\nFailures:\n" + "\n".join(f"- {f}" for f in failures[:10])
        store.send_memo(Memo(
            run_id=run_id, kind="review", from_id=tester.id, to_id=ceo.id,
            subject=f"Test verdict (attempt {attempt}): {status}", body=body[:2000],
        ))
    return verdict
