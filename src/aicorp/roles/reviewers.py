"""Specialist reviewers (software factory, docs/software-factory.md).

After the tester passes a factory task, reviewers judge its diff (the task branch against
the project's branch): medium runs get one review covering security, tests, style and
performance; large runs get four, one per specialty. A review approves when it has no
blocker comment. A rejection goes back to the task's builder (it counts as an attempt);
when every review approves the task moves on to the merge.

The reviewer is one protected seat outside the CEO subtree (like the tester), on the
tester's model, so the builder never grades its own work.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field, ValidationError

from aicorp.models.events import EventType
from aicorp.models.handoffs import Review, ReviewComment
from aicorp.models.memos import Memo
from aicorp.models.org import OWNER, SYSTEM, AgentSpec

if TYPE_CHECKING:
    from aicorp.services import Services

_log = logging.getLogger(__name__)

SUBMIT_REVIEW = "submit_code_review"
SPECIALTY_PROMPTS: dict[str, str] = {
    "security": ("Find security problems: injection, unsafe input handling, secrets in "
                 "code, unsafe file or shell use."),
    "tests": ("Check the tests: do they cover the acceptance criteria and edge cases, and "
              "would they fail if the code were wrong?"),
    "style": ("Check readability and consistency with the rest of the codebase; only flag "
              "what makes the code harder to change."),
    "performance": ("Find avoidable slowness: repeated work, N+1 queries, unbounded loops "
                    "or memory."),
}
CLOSING = "Mark a comment blocker only if the task should not merge without the fix."
DIFF_CHARS = 60_000
REVIEWER_BUDGET_SHARE = 0.1


class SubmitCodeReviewArgs(BaseModel):
    approved: bool = Field(description="True when nothing blocks the merge.")
    comments: list[ReviewComment] = Field(default_factory=list)


def specialties(size: str) -> list[str]:
    return ["security", "tests", "style", "performance"] if size == "large" else ["all"]


def _prompt(specialty: str) -> str:
    if specialty == "all":
        return " ".join(SPECIALTY_PROMPTS.values())
    return SPECIALTY_PROMPTS[specialty]


def ensure_reviewer(services: Services, run_id: str) -> AgentSpec:
    """The run's reviewer seat, hired on first use (protected, outside the CEO subtree,
    on the tester's model)."""
    store = services.store
    found = next((a for a in store.list_agents(run_id) if a.role == "reviewer"), None)
    if found is not None:
        return found
    from aicorp.roles import personas

    run = store.get_run(run_id)
    tester = next((a for a in store.list_agents(run_id) if a.role == "tester"), None)
    model = tester.model if tester else services.settings.model_for_role("tester")
    spec = AgentSpec(
        run_id=run_id, name="reviewer", role="reviewer", team="independent", parent_id=None,
        reports_to=OWNER, tools=[], model=model, depth=0, protected=True,
        budget_usd=round(max(0.01, float(run.company_budget_usd) * REVIEWER_BUDGET_SHARE), 2),
        system_prompt=("You review code changes for a software team. You are independent "
                       "of the builders. Judge only the change in front of you, against "
                       "the task's spec."))
    return personas.hire(store, spec, actor_id=SYSTEM)


def _tool() -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": SUBMIT_REVIEW,
        "description": "Submit your review of the change, once.",
        "parameters": SubmitCodeReviewArgs.model_json_schema()}}


def _latest_report(services: Services, run_id: str, task_id: str) -> dict[str, Any] | None:
    reports = [e.payload.get("data") or {} for e in services.store.events.query(
        run_id, types=[EventType.HANDOFF]) if e.payload.get("schema") == "TestReport"
        and e.payload.get("task_id") == task_id]
    return reports[-1] if reports else None


def _messages(task: Any, specialty: str, diff: str, report: dict[str, Any] | None,
              reviewer: AgentSpec) -> list[Any]:
    from aicorp.roles.tester import UNTRUSTED_NOTICE, untrusted_block

    criteria = "\n".join(f"- {c}" for c in task.acceptance_criteria) or "- (none given)"
    tests = ("\n".join(f"- ran {r}" for r in report.get("ran") or [])
             + "".join(f"\n- could not run: {c}" for c in report.get("could_not_run") or [])
             ) if report else "- (no test report)"
    return [
        SystemMessage(content=(
            f"{reviewer.system_prompt}\n\n{_prompt(specialty)} {CLOSING}\n\nCall "
            f"{SUBMIT_REVIEW} exactly once. Each comment: file, line (if you know it), "
            f"severity (blocker or minor) and what to change.\n\n{UNTRUSTED_NOTICE}")),
        HumanMessage(content=(
            f"Task {task.id}: {task.title}\n\nSpec:\n{task.spec}\n\nAcceptance criteria:\n"
            f"{criteria}\n\nThe independent tester's report:\n{tests}\n\nThe change "
            f"(git diff of the task branch):\n{untrusted_block('diff', diff)}")),
    ]


def _one_review(services: Services, reviewer: AgentSpec, task: Any, specialty: str,
                diff: str, report: dict[str, Any] | None) -> tuple[Review, bool]:
    """(review, skipped). No tool call or bad arguments: approved, marked skipped."""
    from aicorp.roles.tester import _tool_args
    from aicorp.runtime.llm import governed_call

    resp = governed_call(services, reviewer, _messages(task, specialty, diff, report, reviewer),
                         [_tool()], kind="review")
    args = _tool_args(resp.message, SUBMIT_REVIEW)
    try:
        parsed = SubmitCodeReviewArgs.model_validate(args) if args is not None else None
    except ValidationError:
        parsed = None
    if parsed is None:
        return Review(task_id=task.id, specialty=specialty, approved=True), True
    review = Review(task_id=task.id, specialty=specialty, approved=True,
                    comments=parsed.comments)
    review.approved = not review.blockers()
    return review, False


def review_task(services: Services, run_id: str, task_id: str) -> list[Review]:
    """Review one `reviewing` task: one call per specialty, then task.reviewed. Halted /
    TurnAborted from the gate propagate."""
    from aicorp.runtime import factory, llm_router
    from aicorp.runtime import tasks as tasks_mod

    task = tasks_mod.get_task(services, run_id, task_id)
    if task is None or task.status != "reviewing":
        raise ValueError(f"task {task_id} is not waiting for a review")
    reviewer = ensure_reviewer(services, run_id)
    main = services.workspaces.get(run_id)
    base = main.current_branch() or "HEAD"
    diff = main.diff(base, task.commit or f"task/{task.id}", max_chars=DIFF_CHARS) \
        or "(no changes)"
    report = _latest_report(services, run_id, task.id)
    size = llm_router.run_size(services, run_id)
    reviews: list[Review] = []
    skipped: list[bool] = []
    for specialty in specialties(size):
        review, was_skipped = _one_review(services, reviewer, task, specialty, diff, report)
        reviews.append(review)
        skipped.append(was_skipped)
        factory.handoff(services, run_id, review, from_id=reviewer.id,
                        to_id=task.assignee_id or SYSTEM)
    approved = all(r.approved for r in reviews)
    if approved and any(skipped):
        factory.alert_review_skipped(services, run_id, task.id,
                                     "the reviewer gave no usable verdict")
    attempt = task.attempts + 1
    services.store.events.emit(run_id, EventType.TASK_REVIEWED, reviewer.id, payload={
        "task_id": task.id, "approved": approved, "attempt": attempt,
        "reviews": [{**r.model_dump(mode="json"), "skipped": s}
                    for r, s in zip(reviews, skipped)]})
    if not approved and task.assignee_id:
        after = tasks_mod.get_task(services, run_id, task.id)
        if after is not None and after.status == "assigned":
            lines = "\n".join(f"- {f}" for f in after.failures)
            services.store.send_memo(Memo(
                run_id=run_id, kind="review", from_id=reviewer.id, to_id=task.assignee_id,
                subject=f"Task {task.id}: the review asks for changes",
                body=(f"The review of task {task.id} found problems that block the merge:\n"
                      f"{lines}\n\nFix them on your branch, run the tests, then call "
                      f"task_done(task_id=\"{task.id}\", ...) again.")[:4000]))
    return reviews
