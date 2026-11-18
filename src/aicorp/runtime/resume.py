"""`aicorp resume <run_id>` (V5 S4, reliability). FROZEN signature (Phase 0).

Continue a non-terminal run from its LangGraph checkpoint in a fresh process (after a crash
or restart): emit run.resumed, then drive the graph exactly as the original process would
have (an unanswered owner prompt stays pending). A terminal or killed run is refused.
Tool calls replayed after a crash must be idempotent (S4: e.g. write_file of identical
content is a no-op, memo sends deduplicated by a deterministic key).
"""

from __future__ import annotations

import argparse

from aicorp.config import Settings


def cmd_resume(args: argparse.Namespace, settings: Settings) -> int:
    raise NotImplementedError("aicorp resume arrives with V5 stream S4")
