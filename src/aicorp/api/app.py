"""FastAPI app factory. Signature FROZEN (Phase 0); stream S1 implements.

create_app wires the routes listed in aicorp/api/__init__.py, includes
aicorp.api.voice.router (stream S3) and serves src/aicorp/ui as static files at /
(index.html at /). Tests build it with a settings whose home is a tmp dir and fake=True.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastapi import FastAPI

    from aicorp.api.contracts import RunController
    from aicorp.config import Settings

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
SSE_PING_S = 15.0


def create_app(settings: "Settings", *, fake: bool = False, demo: str | None = None,
               controller: "RunController | None" = None,
               poll_interval_s: float = 0.25) -> "FastAPI":
    """controller=None builds the default api.runner.ThreadRunController(settings, fake=,
    demo=). poll_interval_s: how often the SSE stream polls the event log."""
    raise NotImplementedError
