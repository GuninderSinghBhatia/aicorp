"""Company handbook: lessons learned across runs (V6 S3, Part D V6: "long-run memory of
company handbook (lessons learned from past runs, written by HR or CEO at run end)").
FROZEN interface (Phase 0).

- write_lessons: called by the graph's finish node (pre-wired by the Lead) once per run
  after it ended. Writes up to a few short lessons (one LLM call by the HR agent through
  governed_call, so it is gated and charged; the fake LLM is scripted in tests) and emits
  one handbook.entry event per lesson (payload: lesson, template, goal, status, tags).
  Skips when the run never got past planning. Never raises.
- lessons_for: read by ceo_plan (pre-wired) and passed to build_plan_messages via the
  template dict key "handbook_lessons" (list[str]). Lessons are LLM-written, so the CEO
  prompt shows them as untrusted data (like saved-template seat prompts).
- The handbook is folded from handbook.entry events across runs (event-first); a
  per-home index file is allowed as a cache.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from aicorp.services import Services


class Lesson(BaseModel):
    run_id: str
    lesson: str
    template: str = ""
    goal: str = ""
    status: str = ""
    tags: list[str] = Field(default_factory=list)
    ts: str = ""


def write_lessons(services: Services, run_id: str) -> list[Lesson]:
    return []  # Phase 0 stub: V6 S3 implements


def lessons_for(services: Services, goal: str, template: str, *, limit: int = 5
                ) -> list[str]:
    return []  # Phase 0 stub: V6 S3 implements


def all_lessons(services: Services) -> list[Lesson]:
    return []  # Phase 0 stub: V6 S3 implements


def cmd_handbook(args: Any, settings: Any) -> int:
    """`aicorp handbook [--json]`: print the lessons, newest first."""
    raise NotImplementedError("V6 S3 implements cmd_handbook")
