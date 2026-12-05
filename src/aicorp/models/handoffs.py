"""Typed hand-overs between factory roles (docs/software-factory.md).

Agents do not pass work to each other as free-form chat: every hand-over is one of these
models, logged as a `handoff` event (schema, from_id, to_id, task_id, data). Inputs are
bounded by truncation (strings to 2000 chars, lists to 30 items), never rejected, so an
agent's long answer still hands over.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

MAX_TEXT = 2000
MAX_ITEMS = 30

Confidence = Literal["low", "medium", "high"]
Specialty = Literal["all", "security", "tests", "style", "performance"]


def _text(v: Any) -> str:
    return str(v or "")[:MAX_TEXT]


def _items(v: Any) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        v = [v]
    return [str(x)[:MAX_TEXT] for x in list(v)[:MAX_ITEMS]]


class _Bounded(BaseModel):
    @field_validator("*", mode="before")
    @classmethod
    def _bound(cls, v: Any, info: Any) -> Any:
        field = cls.model_fields.get(info.field_name)
        ann = str(field.annotation) if field else ""
        if ann == "<class 'str'>" or ann == "str":
            return _text(v)
        if ann in ("list[str]",):
            return _items(v)
        return v


class TaskHandoff(_Bounded):
    """Builder -> tester: what was built and how sure the builder is."""

    task_id: str
    summary: str
    files_changed: list[str] = Field(default_factory=list)
    tests_run: list[str] = Field(default_factory=list)
    confidence: Confidence = "medium"
    assumptions: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)


class TestReport(_Bounded):
    """Tester -> builder and reviewers: what was run, what passed, what could not run."""

    __test__ = False  # not a pytest test class

    task_id: str
    passed: bool
    ran: list[str] = Field(default_factory=list)
    could_not_run: list[str] = Field(default_factory=list)
    failures: list[str] = Field(default_factory=list)
    commit: str | None = None


class ReviewComment(_Bounded):
    file: str = ""
    line: int | None = None
    severity: Literal["blocker", "minor"]
    text: str


class Review(BaseModel):
    """Reviewer -> builder. Approved when no comment is a blocker."""

    task_id: str
    specialty: Specialty
    approved: bool
    comments: list[ReviewComment] = Field(default_factory=list, max_length=MAX_ITEMS)

    @field_validator("comments", mode="before")
    @classmethod
    def _cap(cls, v: Any) -> Any:
        return list(v or [])[:MAX_ITEMS]

    def blockers(self) -> list[str]:
        return [c.text for c in self.comments if c.severity == "blocker"]


class MergeReport(_Bounded):
    """Merger -> CEO: the task's merge (and PR) outcome."""

    task_id: str
    merged: bool
    sha: str | None = None
    pr_number: int | None = None
    conflicts: list[str] = Field(default_factory=list)
    note: str = ""


class SpecGap(_Bounded):
    """Builder -> CEO: the spec is missing something (peer-to-peer state passing)."""

    task_id: str
    question: str
    blocking: bool = True
