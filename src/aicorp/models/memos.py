"""Memo model. FROZEN CONTRACT (Phase 0). Part C 2.2.

Memos are small; long content goes to workspace files referenced by artifact id or path.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from aicorp.models.org import new_id, utcnow

MemoKind = Literal["task", "spec_gap", "review", "status", "question", "answer", "decision"]
MEMO_KINDS: tuple[str, ...] = ("task", "spec_gap", "review", "status", "question", "answer", "decision")


class Memo(BaseModel):
    id: str = Field(default_factory=new_id)
    run_id: str
    kind: MemoKind
    from_id: str  # agent id or "owner"/"system"
    to_id: str  # agent id (V1). "team:<name>" / "channel:<id>" arrive in V2/V3.
    subject: str
    body: str
    artifact_refs: list[str] = Field(default_factory=list)
    requires_response: bool = False
    thread_id: str = Field(default_factory=new_id)
    created_at: datetime = Field(default_factory=utcnow)
    read_at: datetime | None = None
