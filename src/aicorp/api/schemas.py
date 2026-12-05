"""Request/response models of the V4 API. FROZEN (Phase 0)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from aicorp.models.run import RunStatus
from aicorp.workspace.local import FolderChoice

MAX_BUDGET_USD = 1000.0  # per-run cap the API and CLI accept


class StartRunRequest(BaseModel):
    goal: str = Field(min_length=1, max_length=4000)
    # Finite and bounded: inf / NaN would switch the company cap and the HR freeze off.
    budget_usd: float | None = Field(default=None, gt=0, le=MAX_BUDGET_USD,
                                     allow_inf_nan=False)
    # None: "auto" for the content demo, else "code_company" (same defaults as the CLI).
    template: str | None = None
    # Where the run works on the owner's PC (docs/local-workspace.md); None = the default
    # folder under <home>/workspaces.
    folder: FolderChoice | None = None

    # Work modes (2026-12-04): build a project (one shot or in versions) or complete tasks.
    mode: Literal["project", "tasks"] = "project"
    style: Literal["one_shot", "versions"] = "one_shot"
    # Cloud mode: the same request_id twice (a retry, or two API replicas) starts one run.
    request_id: str | None = Field(default=None, min_length=1, max_length=64,
                                   pattern=r"^[A-Za-z0-9._:-]+$")


class ReviewRequest(BaseModel):
    """Answer a version_review (continue / stop), a tasks_review (add / finish) or a
    software factory merge request (merge: task_id, approve, note)."""

    action: Literal["continue", "stop", "add", "finish", "merge"]
    note: str = Field(default="", max_length=2000)  # feedback for the next version
    text: str = Field(default="", max_length=4000)  # new tasks (action "add")
    task_id: str = Field(default="", max_length=20)  # action "merge"
    approve: bool = False  # action "merge": False sends the task back with the note


class TasksRequest(BaseModel):
    """New tasks for a tasks-mode run (one per line is fine; the CEO turns them into tasks)."""

    text: str = Field(min_length=1, max_length=4000)

    @field_validator("text")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("no tasks given")
        return v


class ApproveRequest(BaseModel):
    approved: bool  # required: an empty body never approves (V4 review)
    note: str = Field(default="", max_length=2000)


class SayRequest(BaseModel):
    """Answer the waiting meeting seat: text to speak, or skip=True."""

    text: str | None = Field(default=None, max_length=2000)
    skip: bool = False
    skip_meetings: bool = False  # also skip later meeting seats of this run
    source: Literal["text", "voice"] = "text"  # recorded in the server log only


class MessageRequest(BaseModel):
    """A message from the owner to the CEO of a run that is working."""

    text: str = Field(min_length=1, max_length=4000)

    @field_validator("text")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("the message is empty")
        return v


class KillRequest(BaseModel):
    reason: str = Field(default="killed from the UI", max_length=500)


class ActionAccepted(BaseModel):
    run_id: str
    action: Literal["start", "approve", "say", "kill", "message", "review", "tasks", "resume"]


class RunSummary(BaseModel):
    run_id: str
    goal: str
    template: str
    status: RunStatus
    killed: bool
    cap_usd: float
    spent_usd: float
    created_at: datetime | None = None  # ts of run.started
    busy: bool = False  # an API action (start/approve/say) is running for this run
    mode: Literal["project", "tasks"] = "project"  # work modes (2026-12-04)
    style: Literal["one_shot", "versions"] = "one_shot"

    # Cut off mid-work (e.g. the app was closed): planning/running, not killed, no action
    # running here and not waiting for the owner. POST /resume continues it.
    interrupted: bool = False


class VoiceConfig(BaseModel):
    """What the browser should do for voice (stream S3)."""

    stt: Literal["browser", "off"] = "browser"  # owner speech -> text (Web Speech API)
    tts: Literal["browser", "off"] = "browser"  # agents' meeting lines -> speech
    push_to_talk_key: str = "Space"
    lang: str = "en-US"
    # speaker name -> voice hints, so each agent keeps the same voice: {"pitch": 1.0, "rate": 1.0}
    voices: dict[str, dict[str, float]] = Field(default_factory=dict)
