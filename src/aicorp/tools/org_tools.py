"""Org tools: declare_done, hire, request_retire. Part C 2.6, 2.7.
V2 stream S1 Hiring owns this file (hire / request_retire handlers).
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from aicorp.errors import ToolDenied
from aicorp.models.org import HireRequest
from aicorp.tools.base import ToolContext, ToolSpec


class DeclareDoneArgs(BaseModel):
    summary: str = Field(description="What was delivered and where (paths).")


class RequestRetireArgs(BaseModel):
    agent: str = Field(description="NAME of one of your own direct reports.")
    reason: str


def _declare_done(ctx: ToolContext, args: DeclareDoneArgs) -> str:
    ctx.services.store.declare_done(ctx.run_id, actor_id=ctx.agent.id, summary=args.summary)
    return "done declared; the independent tester will now verify the deliverable"


def _hire(ctx: ToolContext, args: HireRequest) -> str:
    """services.hiring.hire(caller, args); HireDenied propagates (-> tool.denied)."""
    hiring = ctx.services.hiring
    if hiring is None:
        raise ToolDenied("hiring is not available in this company")
    a = hiring.hire(ctx.services.store.get_agent(ctx.agent.id), args)
    return f"hired {a.name} ({a.role}, budget ${a.budget_usd:.2f})"


def _request_retire(ctx: ToolContext, args: RequestRetireArgs) -> str:
    """Only for the caller's own non-protected direct reports; HR (services.hiring.retire)
    performs it with actor "hr"."""
    hiring = ctx.services.hiring
    if hiring is None:
        raise ToolDenied("hiring is not available in this company")
    store = ctx.services.store
    caller = store.get_agent(ctx.agent.id)
    target = store.get_agent_by_name(ctx.run_id, args.agent)
    if target is None or target.parent_id != caller.id:
        raise ToolDenied(f"{args.agent!r} is not one of your direct reports")
    if target.protected:
        raise ToolDenied(f"{target.name} is protected and cannot be retired")
    if target.status == "retired":
        raise ToolDenied(f"{target.name} is already retired")
    hiring.retire(target.id, actor_id="hr", reason=f"requested by {caller.name}: {args.reason}")
    return f"retired {target.name}; its summary memo was sent to you"


DECLARE_DONE = ToolSpec(
    name="declare_done",
    description="Declare the deliverable ready; the independent tester then verifies it.",
    args_model=DeclareDoneArgs,
    handler=_declare_done,
)
HIRE = ToolSpec(
    name="hire",
    description=(
        "Hire a sub-agent that reports to you. Its budget is carved from yours; its tools "
        "must be a subset of yours. It receives task_subject/task_body as its first memo."
    ),
    args_model=HireRequest,
    handler=_hire,
)
REQUEST_RETIRE = ToolSpec(
    name="request_retire",
    description="Ask HR to retire one of your own direct reports (it hands back a summary).",
    args_model=RequestRetireArgs,
    handler=_request_retire,
)
