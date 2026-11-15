"""Eval result model (V2). FROZEN CONTRACT (V2 Phase 0). Part C 2.17."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from aicorp.models.org import new_id, utcnow


class EvalResult(BaseModel):
    id: str = Field(default_factory=new_id)
    eval_run_id: str  # one id per invocation of the eval runner
    task: str  # task name (evals/tasks/<name>.yaml)
    run_id: str | None = None  # the company run, if one was created
    git_commit: str | None = None  # aicorp commit under test, for cross-commit comparison
    passed: bool  # hidden tests passed (exit 0) and the run finished
    hidden_exit: int | None = None  # REAL exit code of the hidden test suite
    status: str  # company run status, or "error"
    usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    wall_s: float = 0.0
    agents_hired: int = 0
    memos_sent: int = 0
    tester_retries: int = 0
    created_at: datetime = Field(default_factory=utcnow)
