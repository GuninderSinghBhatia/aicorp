"""`aicorp metrics [run_id]` (V5). S3 implements cmd_metrics from the event log."""

from __future__ import annotations

import argparse

from aicorp.config import Settings


def cmd_metrics(args: argparse.Namespace, settings: Settings) -> int:
    raise NotImplementedError("aicorp metrics arrives with V5 stream S3")
