"""`aicorp resume <run_id>` (V5 S4, reliability). FROZEN signature (Phase 0).

Continue a non-terminal run from its LangGraph checkpoint in a fresh process (after a crash
or restart): emit run.resumed, then drive the graph exactly as the original process would
have (an unanswered owner prompt stays pending). A terminal or killed run is refused.
Tool calls replayed after a crash must be idempotent (S4: e.g. write_file of identical
content is a no-op, memo sends deduplicated by a deterministic key).

How a resume works (S4):
- The checkpointer saved the graph after every superstep, plus the writes of tasks that
  finished inside the superstep that was running. LangGraph re-runs only the unfinished
  tasks (e.g. the agent turn that was cut off); finished ones are not run twice.
- A re-run turn repeats its tool calls: write_file of the same content and send_memo of
  the same memo in the same turn are no-ops, so effects are not duplicated. Its LLM calls
  are made (and charged) again: each charge in the ledger still matches exactly one
  llm.call event. Budget reservations live in memory, so a crash leaks none.
- `--fake`: a scripted FakeLLM starts from the top of its scripts in a new process. Resume
  fast-forwards each script past the replies the run already consumed (successful
  llm.call events per agent name), except those of steps that will run again.
"""

from __future__ import annotations

import argparse
import logging
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from aicorp.config import Settings
from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM
from aicorp.models.run import Run

_log = logging.getLogger(__name__)

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
TERMINAL = ("finished", "failed", "halted")


def cmd_resume(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp import cli
    from aicorp.runtime.company import Company

    run_id: str = args.run_id
    fake = bool(getattr(args, "fake", False))
    offline = cli.offline_services(settings)
    run = offline.store.get_run(run_id)  # NotFound -> exit 2 (cli._dispatch)
    if run.status in TERMINAL:
        cli._err(f"run {run_id} already ended (status: {run.status}); nothing to resume")
        return EXIT_USAGE
    if offline.store.is_killed(run_id):
        cli._err(f"run {run_id} was killed; a killed run is not resumed")
        return EXIT_USAGE
    demo = demo_for(run) if fake else "todo"
    services = cli.services_for(settings, fake=fake, skip_planning=False, demo=demo)
    company = Company(services)
    try:
        return _resume(company, run, fake=fake, flags=_flags(fake, demo))
    finally:
        company.close()


def _flags(fake: bool, demo: str) -> str:
    if not fake:
        return ""
    return " --fake" + (f" --demo {demo}" if demo != "todo" else "")


def demo_for(run: Run) -> str:
    """Which scripted demo a --fake run was started with (resume has no --demo flag): the
    demo whose goal the run has, else todo."""
    from aicorp.demo import CONTENT_DEMO_GOAL, V2_DEMO_GOAL

    if run.goal == V2_DEMO_GOAL:
        return "shortener"
    if run.goal == CONTENT_DEMO_GOAL:
        return "content"
    return "todo"


def continue_run(company: Any, run: Run, *, fake: bool,
                 on_resume: Callable[[list[str]], None] | None = None) -> bool:
    """Continue `run` from its checkpoint (shared by `aicorp resume` and the API's resume).

    Returns False and does nothing when the run waits for the owner (resuming must not
    answer for them). Raises WrongState when there is no checkpoint to continue from.
    Otherwise clears a stale git lock, fast-forwards fake scripts, emits run.resumed,
    calls on_resume(next node names), drives the graph and returns True."""
    from aicorp.api.contracts import WrongState
    from aicorp.runtime.graph import graph_config

    services = company.services
    run_id = run.id
    snap = company.graph.get_state(graph_config(services, run_id))
    if snap.interrupts:
        return False
    if not snap.next:
        raise WrongState(f"run {run_id} has no checkpoint to continue from (status: {run.status})")
    _clear_stale_git_lock(services, run_id)
    replayed: dict[str, int] = {}
    if fake:
        replayed = fast_forward_fake(services.llm, services, run_id, snap)
    next_nodes = sorted(set(snap.next))
    services.store.events.emit(
        run_id, EventType.RUN_RESUMED, SYSTEM,
        payload={
            "from_status": run.status,
            "checkpoint_id": (snap.config.get("configurable") or {}).get("checkpoint_id"),
            "next": next_nodes,
            "superstep": (snap.values or {}).get("superstep", 0),
            "fake": fake,
            "skipped_script_items": replayed if fake else None,
        },
    )
    if on_resume is not None:
        on_resume(next_nodes)
    company._invoke(None, run_id)  # a crash inside ends the run as failed, like start/approve
    return True


def _resume(company: Any, run: Run, *, fake: bool, flags: str) -> int:
    from aicorp import cli
    from aicorp.api.contracts import WrongState

    run_id = run.id
    try:
        resumed = continue_run(
            company, run, fake=fake,
            on_resume=lambda nxt: cli._out(
                f"Resuming run {run_id} from its checkpoint (next: {', '.join(nxt)})."))
    except WrongState as exc:
        cli._err(str(exc))
        return EXIT_FAILED
    report = company.report(run_id)
    if not resumed:
        # Waiting for the owner: resuming must not answer for them.
        _print_pending(report, flags)
        return EXIT_OK
    report = cli._meeting_loop(company, report, skip=False, flags=flags)
    if report.pending is not None:
        _print_pending(report, flags)
        return EXIT_OK
    cli._print_final(report)
    return cli._exit_code(report)


def _print_pending(report: Any, flags: str) -> None:
    from aicorp import cli

    pending = report.pending or {}
    if pending.get("kind") == "org_approval":
        cli._out(f"run {report.run_id} is waiting for the owner to approve the org chart:")
        cli._out(f"  aicorp approve {report.run_id}{flags}")
        cli._out(f"  aicorp approve {report.run_id}{flags} --reject")
    elif pending.get("kind") == "meeting":
        cli._out(f"run {report.run_id} is waiting for the owner in a meeting:")
        cli._out(f'  aicorp say {report.run_id} "your words"{flags}')
        cli._out(f"  aicorp say {report.run_id} --skip{flags}")
    else:
        cli._out(f"run {report.run_id} is waiting for the owner ({pending.get('kind')}).")


def _clear_stale_git_lock(services: Any, run_id: str) -> None:
    """A process killed in the middle of `git commit` leaves index.lock behind, and every
    later workspace commit would fail. The process that held it is gone (that is why the
    run is being resumed), so remove it."""
    try:
        git_dir = services.workspaces.get(run_id).git_dir
        # Software factory: each task worktree has its own index (and lock).
        locks = [git_dir / "index.lock", *(git_dir / "worktrees").glob("*/index.lock")]
        for lock in locks:
            if lock.exists():
                lock.unlink()
                _log.warning("removed a stale git lock %s for run %s", lock, run_id,
                             extra={"run_id": run_id})
    except Exception:  # noqa: BLE001 - a missing workspace is reported by the graph
        pass


def _as_utc(value: Any) -> datetime:
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def finished_turn_agents(snap: Any) -> set[str]:
    """Agent names whose turn in the interrupted superstep finished (their writes were
    saved with the checkpoint, so LangGraph will not run them again)."""
    names: set[str] = set()
    for task in getattr(snap, "tasks", ()) or ():
        result = getattr(task, "result", None)
        if isinstance(result, dict):
            for line in result.get("turn_log") or []:
                names.add(str(line).split(":", 1)[0])
    return names


def consumed_llm_calls(services: Any, run_id: str, snap: Any) -> Counter[str]:
    """Successful llm.call events per agent name (side identities like "ceo@meeting"
    included) that will NOT be repeated by the resume: calls made after the checkpoint by
    steps that re-run are left out."""
    since = _as_utc(snap.created_at) if getattr(snap, "created_at", None) else None
    finished = finished_turn_agents(snap)
    counts: Counter[str] = Counter()
    for event in services.store.events.query(run_id, types=[EventType.LLM_CALL]):
        if event.payload.get("error"):
            continue
        name = str(event.payload.get("agent_name") or "")
        if since is not None and _as_utc(event.ts) >= since and name not in finished:
            continue  # made by a step that runs again
        counts[name] += 1
    return counts


def fast_forward_fake(llm: Any, services: Any, run_id: str, snap: Any) -> dict[str, int]:
    """Drop the script items a scripted FakeLLM already played in the crashed process, so
    the resumed run continues where the company was. Returns {script key: items dropped}.
    No-op for real clients (they have no scripts)."""
    scripts = getattr(llm, "scripts", None)
    if not isinstance(scripts, dict):
        return {}
    dropped: dict[str, int] = {}
    lock = getattr(llm, "_lock", None)
    for name, n in consumed_llm_calls(services, run_id, snap).items():
        key = _script_key(services, run_id, name, scripts)
        if key is None:
            continue
        queue = scripts[key]
        if lock is not None:
            with lock:
                k = min(n, len(queue))
                del queue[:k]
        else:
            k = min(n, len(queue))
            del queue[:k]
        dropped[key] = dropped.get(key, 0) + k
    return dropped


def _script_key(services: Any, run_id: str, name: str, scripts: dict[str, Any]) -> str | None:
    """The FakeLLM looks scripts up by agent NAME, then ROLE (side identities rename both,
    e.g. "ceo@meeting")."""
    if name in scripts:
        return name
    base, at, side = name.partition("@")
    agent = services.store.get_agent_by_name(run_id, base)
    if agent is None:
        return None
    role = f"{agent.role}{at}{side}"
    return role if role in scripts else None
