"""Budget models. FROZEN CONTRACT (Phase 0). Part C 2.8."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from aicorp.models.org import new_id, utcnow


class Usage(BaseModel):
    """Token usage of one LLM call."""

    tokens_in: int = 0
    tokens_out: int = 0


class LedgerEntry(BaseModel):
    id: str = Field(default_factory=new_id)
    run_id: str
    agent_id: str
    model: str
    tokens_in: int
    tokens_out: int
    usd: float
    created_at: datetime = Field(default_factory=utcnow)
