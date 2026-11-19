"""`aicorp audit <run_id>`: verify a run's hash-chained event log (V5). S2 implements
cmd_audit using bus.hashchain.verify(store.events.query(run_id), store.events.hashes(run_id)).
Exit 0 when the chain verifies, 1 when it is broken (print the first bad seq and reason).

Read-only: it opens the configured store (SQLite or Postgres via bus.factory.open_store),
recomputes the chain and changes nothing (so it emits no event). A run id with no events
and no run row is unknown: NotFound propagates and the CLI exits 2.
"""

from __future__ import annotations

import argparse
import sys

from aicorp.config import Settings

EXIT_OK = 0
EXIT_BROKEN = 1


def cmd_audit(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.bus.factory import open_store
    from aicorp.bus.hashchain import verify

    run_id = str(args.run_id)
    store = open_store(settings)
    try:
        events = store.events.query(run_id)
        hashes = store.events.hashes(run_id)
        if not events and not hashes:
            store.get_run(run_id)  # NotFound -> usage error in the CLI
        ok, bad_seq, reason = verify(events, hashes)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()
    if ok:
        head = hashes[-1][2] if hashes and hashes[-1][2] else "-"
        print(f"audit ok: run {run_id}: {len(events)} events, hash chain verified "
              f"(head {head[:16]})", flush=True)
        return EXIT_OK
    where = f"seq {bad_seq}" if bad_seq is not None else "the event count"
    print(f"audit FAILED: run {run_id}: chain broken at {where}: {reason}", file=sys.stderr,
          flush=True)
    print(f"audit FAILED: run {run_id} ({len(events)} events read)", flush=True)
    return EXIT_BROKEN
