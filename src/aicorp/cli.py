"""`aicorp` command line. S5 CLI implements. Part D V1 item 9.

Commands (FROZEN names and flags; S5 fills in behaviour):
  aicorp run "<goal>" [--budget USD] [--yes] [--fake]
      Start a run, print the proposed org chart + spec, then ask to approve (or approve
      immediately with --yes). Without --yes and with no TTY, print the run id and the
      `aicorp approve <run_id>` command and exit. At the end print verdict + cost report.
  aicorp approve <run_id> [--reject] [--note TEXT] [--fake]
  aicorp kill <run_id> [--reason TEXT]
  aicorp events <run_id> [--follow] [--type TYPE ...] [--json]

--fake uses the scripted demo company (aicorp.demo) instead of a real model.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="aicorp", description="Run an AI company from one prompt.")
    sub = p.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="start a run from a prompt")
    run.add_argument("goal")
    run.add_argument("--budget", type=float, default=None, help="company spend cap in USD")
    run.add_argument("--yes", action="store_true", help="approve the org chart without asking")
    run.add_argument("--fake", action="store_true", help="use the scripted demo LLM")

    ap = sub.add_parser("approve", help="approve (or reject) a proposed org chart")
    ap.add_argument("run_id")
    ap.add_argument("--reject", action="store_true")
    ap.add_argument("--note", default="")
    ap.add_argument("--fake", action="store_true")

    k = sub.add_parser("kill", help="stop a run now")
    k.add_argument("run_id")
    k.add_argument("--reason", default="owner pressed kill")

    ev = sub.add_parser("events", help="print a run's event log")
    ev.add_argument("run_id")
    ev.add_argument("--follow", action="store_true")
    ev.add_argument("--type", action="append", default=None)
    ev.add_argument("--json", action="store_true")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    raise NotImplementedError(f"S5 CLI: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
