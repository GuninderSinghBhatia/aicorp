"""`aicorp audit <run_id>`: verify a run's hash-chained event log (V5). S2 implements
cmd_audit using bus.hashchain.verify(store.events.query(run_id), store.events.hashes(run_id)).
Exit 0 when the chain verifies, 1 when it is broken (print the first bad seq and reason)."""

from __future__ import annotations

import argparse

from aicorp.config import Settings


def cmd_audit(args: argparse.Namespace, settings: Settings) -> int:
    raise NotImplementedError("aicorp audit arrives with V5 stream S2")
