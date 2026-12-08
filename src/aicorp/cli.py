"""`aicorp` command line. S5 CLI implements. Part D V1 item 9.

Commands (FROZEN names and flags; S5 fills in behaviour):
  aicorp run "<goal>" [--budget USD] [--yes] [--fake [--demo todo|shortener|content]]
      Start a run, print the proposed org chart + spec, then ask to approve (or approve
      immediately with --yes). Without --yes and with no TTY, print the run id and the
      `aicorp approve <run_id>` command and exit. At the end print verdict + cost report.
  aicorp approve <run_id> [--reject] [--note TEXT] [--fake [--demo todo|shortener|content]]
  aicorp kill <run_id> [--reason TEXT]
  aicorp events <run_id> [--follow] [--type TYPE ...] [--json]
V2 (FROZEN; bodies live in aicorp.roles.templates_store and aicorp.evals.runner):
  aicorp run ... [--template NAME]       start from a built-in or saved template
  aicorp org <run_id>                    org tree with budgets, status and spend
  aicorp save-template <run_id> <name> [--force]   save a finished run's org chart as a
                                         template (--force overwrites a saved one)
  aicorp templates                       list saved templates
  aicorp eval [--task NAME ...] [--fake] [--tasks-dir DIR]   run golden tasks
  aicorp eval-results [--eval-run ID]    print stored eval results

--fake uses a scripted demo company (aicorp.demo) instead of a real model; --demo picks
which one (todo: the V1 todo CLI; shortener: the V2 URL shortener with a spec gap, a hire
and, with --budget 0.5, the HR hiring freeze; content: the V3 content studio, where the CEO
picks the content_studio template). --demo is ignored without --fake.
V6: submit, worker, jobs (S1); routing, forecast (S2); handbook, template-export,
template-import (S3). See build_parser.
V3:
  aicorp say <run_id> ["words"] [--skip] [--skip-meetings] [--fake [--demo NAME]]
      speak (or skip) in the strategy meeting a run is waiting on
Local workspace folders (docs/local-workspace.md):
  aicorp run ... --folder PATH [--existing] [--init-git] [--dry-run] [--allow-deletes]
  aicorp folder <run_id> [--apply] [--approve-deletes [PATH ...]] [--keep-deletes [PATH ...]]
      where a run works, the deletes waiting for you and what applying would change
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any

from aicorp.api.schemas import MAX_BUDGET_USD
from aicorp.config import FAKE_MODEL, Settings
from aicorp.demo import DEMOS
from aicorp.errors import AicorpError, NotFound
from aicorp.models.events import Event, EventType
from aicorp.redact import redact as redact_text
from aicorp.runtime.company import Company, RunReport
from aicorp.services import Services, build_services

TERMINAL_STATUSES = ("finished", "failed", "halted")
EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="aicorp", description="Run an AI company from one prompt.")
    sub = p.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="start a run from a prompt")
    run.add_argument("goal")
    run.add_argument("--budget", type=float, default=None, help="company spend cap in USD")
    run.add_argument("--yes", action="store_true", help="approve the org chart without asking")
    run.add_argument("--fake", action="store_true", help="use the scripted demo LLM")
    run.add_argument("--skip-meetings", action="store_true",
                     help="skip your seat in milestone meetings (implied by --yes)")
    run.add_argument("--demo", choices=DEMOS, default="todo",
                     help="which scripted demo company --fake plays (default: todo)")
    run.add_argument("--mode", choices=("project", "tasks"), default="project",
                     help="build a project, or complete a list of tasks (one per line)")
    run.add_argument("--versions", action="store_true",
                     help="build the project in versions, basic first; you review each one")

    rv = sub.add_parser("review", help="answer a 'version ready' or 'tasks done' checkpoint")
    rv.add_argument("run_id")
    rvg = rv.add_mutually_exclusive_group(required=True)
    rvg.add_argument("--continue", dest="go", action="store_true",
                     help="build the next version")
    rvg.add_argument("--stop", action="store_true", help="stop after this version")
    rvg.add_argument("--add", default=None, metavar="TASKS", help="add more tasks")
    rvg.add_argument("--finish", action="store_true", help="finish the tasks run")
    rv.add_argument("--note", default="", help="feedback for the next version")
    rv.add_argument("--fake", action="store_true")

    run.add_argument("--folder", default=None, metavar="PATH",
                     help="work on your PC: a parent folder for a new project folder, or "
                          "with --existing a folder of your own code (docs/local-workspace.md)")
    run.add_argument("--existing", action="store_true",
                     help="--folder is your existing code: the work comes back as a branch "
                          "aicorp/<task> in its git repo; your files are never edited")
    run.add_argument("--init-git", action="store_true",
                     help="with --existing: the folder is not a git repo yet; allow "
                          "`git init` there and a snapshot commit first")
    run.add_argument("--dry-run", action="store_true", default=None,
                     help="with --folder: nothing is written to your folder until you run "
                          "`aicorp folder RUN --apply`")
    run.add_argument("--allow-deletes", action="store_true", default=None,
                     help="with --folder: agents may delete files without asking you")
    run.add_argument("--attach", action="append", default=None, metavar="FILE",
                     help="give the team a file (repeat for more): it goes into the project "
                          "as attachments/<name>")

    ap = sub.add_parser("approve", help="approve (or reject) a proposed org chart")
    ap.add_argument("run_id")
    ap.add_argument("--reject", action="store_true")
    ap.add_argument("--note", default="")
    ap.add_argument("--fake", action="store_true")
    ap.add_argument("--skip-meetings", action="store_true")
    ap.add_argument("--demo", choices=DEMOS, default="todo",
                    help="the scripted demo the run was started with (--fake only)")

    k = sub.add_parser("kill", help="stop a run now")
    k.add_argument("run_id")
    k.add_argument("--reason", default="owner pressed kill")

    ev = sub.add_parser("events", help="print a run's event log")
    ev.add_argument("run_id")
    ev.add_argument("--follow", action="store_true")
    ev.add_argument("--type", action="append", default=None)
    ev.add_argument("--json", action="store_true")
    # ---- V2 ----
    run.add_argument("--template", default=None,
                     help="built-in or saved template, or 'auto' to let the CEO choose "
                          "(default: code_company; auto with --fake --demo content)")
    org = sub.add_parser("org", help="show a run's org tree with budgets and spend")
    org.add_argument("run_id")
    st = sub.add_parser("save-template", help="save a finished run's org chart as a template")
    st.add_argument("run_id")
    st.add_argument("name")
    st.add_argument("--force", action="store_true",
                    help="overwrite a saved template with the same name")
    sub.add_parser("templates", help="list saved templates")
    evp = sub.add_parser("eval", help="run the golden eval tasks")
    evp.add_argument("--task", action="append", default=None, help="task name (repeatable)")
    evp.add_argument("--fake", action="store_true", help="use each task's scripted fake LLM")
    evp.add_argument("--tasks-dir", default="evals/tasks")
    evr = sub.add_parser("eval-results", help="print stored eval results")
    evr.add_argument("--eval-run", default=None)
    # ---- V3 ----
    say = sub.add_parser("say", help="speak (or skip) in the meeting a run is waiting on")
    say.add_argument("run_id")
    say.add_argument("text", nargs="?", default="")
    say.add_argument("--skip", action="store_true")
    say.add_argument("--skip-meetings", action="store_true",
                     help="also skip any later meeting seats in this run")
    say.add_argument("--fake", action="store_true",
                     help="the run uses the scripted demo LLM (as passed to run/approve)")
    say.add_argument("--demo", choices=DEMOS, default="todo",
                     help="the scripted demo the run was started with (--fake only)")
    # ---- V4 ----
    sv = sub.add_parser("serve", help="run the office UI and API (http://127.0.0.1:8765)")
    sv.add_argument("--host", default="127.0.0.1",
                    help="interface to bind (default 127.0.0.1; V4 has no auth)")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--fake", action="store_true",
                    help="runs started from the UI use the scripted demo LLM")
    sv.add_argument("--demo", choices=DEMOS, default="todo",
                    help="which scripted demo company (--fake only)")
    rp = sub.add_parser("replay", help="replay a run from its event log (no LLM calls)")
    rp.add_argument("run_id")
    rp.add_argument("--at", type=int, default=None, metavar="SEQ",
                    help="show the company as it was right after event SEQ")
    rp.add_argument("--json", action="store_true", help="print the snapshot as JSON")
    rp.add_argument("--step", action="store_true", help="one line per event")
    # V5 (stream-owned commands; each module implements its cmd_*)
    au = sub.add_parser("audit", help="verify a run's hash-chained event log")
    au.add_argument("run_id")
    me = sub.add_parser("metrics", help="tokens, dollars and outcomes per agent, team and run")
    me.add_argument("run_id", nargs="?", default=None)
    me.add_argument("--json", action="store_true")
    tr = sub.add_parser("trace", help="who did what, managed whom, handed off to whom, "
                                      "cost and failures in one run")
    tr.add_argument("run_id")
    tr.add_argument("--agent", default=None, help="one agent's activity (name or id)")
    tr.add_argument("--json", action="store_true")
    rs = sub.add_parser("resume", help="continue a run from its checkpoint after a restart")
    rs.add_argument("run_id")
    rs.add_argument("--fake", action="store_true", help="use the scripted fake LLM")
    # ---- V6 (FROZEN names; bodies in runtime/worker_cli, economics/, roles/) ----
    sb = sub.add_parser("submit", help="queue a run for the worker processes")
    sb.add_argument("goal")
    sb.add_argument("--budget", type=float, default=None)
    sb.add_argument("--template", default="code_company")
    sb.add_argument("--yes", action="store_true", help="also queue the approval")
    wk = sub.add_parser("worker", help="run queued jobs (start, approve, say)")
    wk.add_argument("--once", action="store_true", help="stop when nothing is ready")
    wk.add_argument("--parallel", type=int, default=4)
    wk.add_argument("--fake", action="store_true")
    wk.add_argument("--demo", choices=DEMOS, default="todo")
    jb = sub.add_parser("jobs", help="list queued and finished jobs")
    jb.add_argument("--run", default=None)
    jb.add_argument("--json", action="store_true")
    ro = sub.add_parser("routing", help="per-role model routing from eval data")
    ro.add_argument("action", nargs="?", choices=["show", "suggest", "apply"], default="show")
    ro.add_argument("--max-pass-drop", type=float, default=0.05)
    fc = sub.add_parser("forecast", help="cost forecast of a run's proposed org chart")
    fc.add_argument("run_id")
    fc.add_argument("--json", action="store_true")
    hb = sub.add_parser("handbook", help="lessons learned from past runs")
    hb.add_argument("--json", action="store_true")
    te = sub.add_parser("template-export", help="write a template to a portable file")
    te.add_argument("name")
    te.add_argument("path")
    te.add_argument("--force", action="store_true")
    ti = sub.add_parser("template-import", help="import a template file (secrets scrubbed)")
    ti.add_argument("path")
    ti.add_argument("--name", default=None)
    ti.add_argument("--force", action="store_true")
    fo = sub.add_parser("folder", help="a run's folder: deletes waiting for you, dry-run apply")
    fo.add_argument("run_id")
    fo.add_argument("--apply", action="store_true",
                    help="write the work into your folder (dry run) or hand back the branch")
    fo.add_argument("--approve-deletes", nargs="*", default=None, metavar="PATH",
                    help="delete these waiting files (none given: all of them)")
    fo.add_argument("--keep-deletes", nargs="*", default=None, metavar="PATH",
                    help="keep these waiting files (none given: all of them)")
    ac = sub.add_parser("account", help="connect your Claude Console or OpenAI API key")
    ac.add_argument("action", nargs="?", default="status",
                    choices=["status", "set-key", "clear-key", "test"])
    ac.add_argument("--provider", choices=["anthropic", "openai"], default="anthropic",
                    help="which API key set-key / clear-key handles (default anthropic)")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point. Exit codes: 0 finished (or waiting for approval), 1 failed/halted,
    2 usage errors (bad flags, unknown run id, unknown event type)."""
    _safe_console()
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse: 2 on usage errors, 0 on --help
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    settings = Settings.from_env()
    root_level = logging.getLogger().level
    log_handlers = configure_logging(settings)
    try:
        return _dispatch(args, settings)
    finally:
        _remove_handlers(log_handlers)
        logging.getLogger().setLevel(root_level)


def _cmd_account(args: argparse.Namespace, settings: Settings) -> int:
    """status | set-key (read from a hidden prompt or stdin, never argv: argv lands in
    shell history) | clear-key | test (one tiny Claude Haiku 5.5 call)."""
    import getpass

    from aicorp import account, credentials, openai_credentials

    store = openai_credentials if args.provider == "openai" else credentials
    if args.action == "set-key":
        label = "OpenAI API key" if args.provider == "openai" else "Claude Console API key"
        key = (getpass.getpass(f"{label} (hidden): ") if sys.stdin.isatty()
               else sys.stdin.readline())
        try:
            where = store.save_key(settings.home, key)
        except credentials.CredentialError as exc:
            print(f"Not saved: {exc}", file=sys.stderr)
            return EXIT_USAGE
        print(f"Saved ({'OS keyring' if where == 'keyring' else 'owner-only file'}).")
    elif args.action == "clear-key":
        print("Removed the saved key." if store.clear_key(settings.home)
              else "No saved key to remove.")
    elif args.action == "test":
        res = account.test_connection(settings)
        if not res["ok"]:
            print(f"Connection failed: {res['reason']}", file=sys.stderr)
            return EXIT_FAILED
        print(f"Connected: {res['model']} answered in {res['latency_ms']} ms, "
              f"{res['tokens_in']}+{res['tokens_out']} tokens, ${res['cost_usd']:.6f}.")
        return EXIT_OK
    info = account.describe(settings)
    labels = {"env": "ANTHROPIC_API_KEY environment variable", "keyring": "OS keyring",
              "file": "owner-only file", "profile": "`ant auth login` profile",
              "none": "not connected"}
    print(f"Claude account: {labels[info['method']]}"
          + (f" ({info['hint']})" if info["hint"] else ""))
    for role, model in info["role_models"].items():
        print(f"  {role:8} {model}  effort {info['role_effort'].get(role, '')}")
    if not info["connected"]:
        print("Connect with: aicorp account set-key   (or `ant auth login`)")
    return EXIT_OK


def _dispatch(args: argparse.Namespace, settings: Settings) -> int:
    handlers: dict[str, Callable[[argparse.Namespace, Settings], int]] = {
        "run": _cmd_run,
        "approve": _cmd_approve,
        "kill": _cmd_kill,
        "events": _cmd_events,
        "org": _cmd_org,
        "save-template": _cmd_save_template,
        "templates": _cmd_templates,
        "eval": _cmd_eval,
        "eval-results": _cmd_eval_results,
        "say": _cmd_say,
        "review": _cmd_review,
        "serve": _cmd_serve,
        "replay": _cmd_replay,
        "audit": _cmd_audit,
        "metrics": _cmd_metrics,
        "trace": _cmd_trace,
        "resume": _cmd_resume,
        "submit": _cmd_v6,
        "worker": _cmd_v6,
        "jobs": _cmd_v6,
        "routing": _cmd_v6,
        "forecast": _cmd_v6,
        "handbook": _cmd_v6,
        "template-export": _cmd_v6,
        "template-import": _cmd_v6,
        "account": _cmd_account,
        "folder": _cmd_folder,
    }
    try:
        return handlers[args.command](args, settings)
    except NotFound as exc:
        _err(f"unknown run or record: {exc}")
        return EXIT_USAGE
    except AicorpError as exc:
        _err(f"error: {exc}")
        return EXIT_FAILED


def _cmd_v6(args: argparse.Namespace, settings: Settings) -> int:
    """V6 commands. Phase 0: each stream implements its module's cmd_* function."""
    import importlib

    target = {
        "submit": ("aicorp.runtime.worker_cli", "cmd_submit"),
        "worker": ("aicorp.runtime.worker_cli", "cmd_worker"),
        "jobs": ("aicorp.runtime.worker_cli", "cmd_jobs"),
        "routing": ("aicorp.economics.routing", "cmd_routing"),
        "forecast": ("aicorp.economics.forecast_cli", "cmd_forecast"),
        "handbook": ("aicorp.roles.handbook", "cmd_handbook"),
        "template-export": ("aicorp.roles.template_cli", "cmd_template_export"),
        "template-import": ("aicorp.roles.template_cli", "cmd_template_import"),
    }[args.command]
    try:
        fn = getattr(importlib.import_module(target[0]), target[1])
    except (ImportError, AttributeError):
        _err(f"aicorp {args.command}: not available yet")
        return EXIT_USAGE
    return int(fn(args, settings))


def _cmd_audit(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.security.audit import cmd_audit

    return cmd_audit(args, settings)


def _cmd_metrics(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.observability.metrics import cmd_metrics

    return cmd_metrics(args, settings)


def _cmd_trace(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.observability.trace import cmd_trace

    return cmd_trace(args, settings)


def _cmd_resume(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.runtime.resume import cmd_resume

    return cmd_resume(args, settings)


# ---- logging (Part C 2.14, V1 basic) ------------------------------------------

LOG_FILE_NAME = "aicorp.log"


class JsonLogFormatter(logging.Formatter):
    """One JSON object per line: ts, level, logger, msg, run_id (from `extra`), trace_id /
    span_id / span / agent_id (from the open work span), exc.
    Everything textual goes through aicorp.redact.redact."""

    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact_text(record.getMessage()),
        }
        run_id = getattr(record, "run_id", None)
        if run_id:
            data["run_id"] = str(run_id)
        # Observability: the open work span of this thread names the trace, span and agent,
        # so no caller passes ids by hand (docs/observability.md section 4).
        from aicorp.observability.spans import current as current_span

        span = current_span()
        if span is not None and span.id:
            data.setdefault("run_id", span.run_id)
            data.update(trace_id=data["run_id"], span_id=span.id, span=span.name)
            if span.agent_id:
                data["agent_id"] = span.agent_id
        elif run_id:
            data["trace_id"] = str(run_id)
        if record.exc_info:
            data["exc"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(data, default=str)


class BriefLogFormatter(logging.Formatter):
    """stderr: one short redacted line, no traceback (the full one is in the log file)."""

    def format(self, record: logging.LogRecord) -> str:
        msg = redact_text(record.getMessage()).splitlines()[0] if record.getMessage() else ""
        return f"aicorp {record.levelname.lower()}: {msg[:300]}"


def configure_logging(settings: Settings) -> list[logging.Handler]:
    """Root logger -> JSON lines in <AICORP_HOME>/aicorp.log (INFO+), and WARNING+ briefly
    to stderr. Returns the handlers so main() can remove them. CLI stdout is untouched."""
    root = logging.getLogger()
    added: list[logging.Handler] = []
    try:
        settings.home.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(settings.home / LOG_FILE_NAME, encoding="utf-8")
        fh.setLevel(logging.INFO)
        fh.setFormatter(JsonLogFormatter())
        added.append(fh)
    except OSError as exc:
        _err(f"aicorp warning: cannot open log file ({exc}); logging to stderr only")
    sh = logging.StreamHandler(sys.stderr)
    sh.setLevel(logging.WARNING)
    sh.setFormatter(BriefLogFormatter())
    added.append(sh)
    for handler in added:
        root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
    return added


def _remove_handlers(handlers: list[logging.Handler]) -> None:
    root = logging.getLogger()
    for handler in handlers:
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:  # noqa: BLE001
            pass


# ---- commands ---------------------------------------------------------------


def _attach_files(args: argparse.Namespace, settings: Settings) -> list[str] | None:
    """--attach FILE for `aicorp run`: the ids of the files, kept until the run takes
    them. None (after saying why) when one cannot be used."""
    from pathlib import Path

    from aicorp import attachments as att

    paths = list(getattr(args, "attach", None) or [])
    if len(paths) > att.MAX_FILES:
        _err(f"attach at most {att.MAX_FILES} files")
        return None
    ids: list[str] = []
    for raw in paths:
        f = Path(raw).expanduser()
        try:
            if not f.is_file():
                raise att.AttachmentError(f"{raw} is not a file")
            if f.stat().st_size > att.MAX_BYTES:
                raise att.AttachmentError(f"{f.name} is over {att.MAX_BYTES // (1024 * 1024)} MB")
            ids.append(str(att.save(settings.home, f.name, f.read_bytes())["id"]))
        except (att.AttachmentError, OSError) as exc:
            for att_id in ids:
                att.discard(settings.home, att_id)
            _err(str(exc))
            return None
    return ids


def _folder_choice(args: argparse.Namespace, settings: Settings) -> Any:
    """--folder for `aicorp run`: None (default folder), a FolderChoice dict, or "cancel"
    (bad folder, or the owner said no). Shows the resolved folder, and for an existing one
    its summary, and asks before using it (unless --yes)."""
    if not getattr(args, "folder", None):
        if getattr(args, "existing", False) or getattr(args, "init_git", False):
            _err("--existing and --init-git need --folder PATH")
            return "cancel"
        return None
    from aicorp.workspace.local import FolderChoice, FolderError, check_choice

    choice = FolderChoice(
        mode="existing" if args.existing else "new", path=args.folder,
        init_git=bool(args.init_git),
        dry_run=True if getattr(args, "dry_run", None) else None,
        delete_policy="allow" if getattr(args, "allow_deletes", None) else None)
    try:
        info = check_choice(choice, goal=args.goal, aicorp_home=settings.home)
    except FolderError as exc:
        _err(f"--folder: {exc}")
        return "cancel"
    if info["mode"] == "new":
        _out(f"New project folder: {info['root']}")
    else:
        s = info["summary"]
        git = s["git"]
        _out(f"Existing folder: {info['source']}")
        stack = ", ".join(s["stack"]) or "not detected"
        _out(f"  {s['files']}{'+' if s['files_capped'] else ''} files; stack: {stack}")
        if git.get("repo"):
            _out(f"  git: branch {git.get('branch') or '(detached)'}, "
                 f"{git.get('uncommitted') or 0} uncommitted change(s) (not copied)")
        else:
            _out("  not a git repo")
        _out("  AI Corp works on a copy of its last commit; the work comes back as a branch "
             "aicorp/<task>. Your files and current branch are not touched.")
        if info.get("needs_init") or info.get("empty_repo"):
            if not choice.init_git:
                _err("this folder needs `git init` and a snapshot commit first: "
                     "add --init-git to allow it")
                return "cancel"
    if not args.yes:
        try:
            answer = input("Use this folder? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            _out("Not started.")
            return "cancel"
    return choice.model_dump(exclude_none=True)


def _cmd_folder(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.workspace import local

    services = _offline_services(settings)
    run_id = args.run_id
    services.store.get_run(run_id)  # NotFound -> usage error
    rec = local.load_record(settings.home, run_id)
    if rec is None:
        _out(f"Run {run_id} works in AI Corp's own folder; nothing to approve or apply.")
        return EXIT_OK
    for flag, approve in (("approve_deletes", True), ("keep_deletes", False)):
        paths = getattr(args, flag)
        if paths is not None:
            res = local.decide_deletes(services, run_id, paths or None, approve=approve)
            _out(f"{'Deleted' if approve else 'Kept'}: {', '.join(res['paths'])}")
    if args.apply:
        res = local.apply(services, run_id)
        if res.get("skipped"):
            _out(f"Nothing applied: {res['skipped']}.")
        elif res.get("unchanged"):
            _out("Already up to date.")
        elif "branch" in res:
            _out(f"Handed back as branch {res['branch']} in {res['source']}.")
        else:
            _out(f"Applied {res['total']} change(s) to {res['target']}.")
    rec = local.load_record(settings.home, run_id) or rec
    _out(f"Folder: {rec.root} ({rec.mode}{', dry run' if rec.dry_run else ''}; deletes: "
         f"{'ask first' if rec.delete_policy == 'approval' else 'allowed'})")
    if rec.target:
        _out(f"Applies to: {rec.target}{' (not yet applied)' if not rec.applied else ''}")
    waiting = local.pending_deletes(settings.home, run_id)
    if waiting:
        _out(f"Deletes waiting for you ({len(waiting)}):")
        for d in waiting:
            _out(f"  {d['path']}  (asked by {d['by'] or 'system'})")
    plan = local.planned(services, run_id)
    if plan.get("applies"):
        _out(f"Applying now would change {plan['total']} file(s):")
        for c in plan["changes"][:50]:
            _out(f"  {c['action']:8} {c['path']}")
    return EXIT_OK


def _cmd_run(args: argparse.Namespace, settings: Settings) -> int:
    if args.budget is not None and not (0 < args.budget <= MAX_BUDGET_USD):
        # Also rejects inf / nan, which would switch the company cap off.
        _err(f"--budget must be a positive number of US dollars, at most {MAX_BUDGET_USD:g}")
        return EXIT_USAGE
    from aicorp import account, credentials

    try:
        account.require_connected(settings, fake=args.fake)
    except credentials.CredentialError as exc:
        _err(str(exc))
        return EXIT_USAGE
    style = "versions" if args.versions else "one_shot"
    folder = _folder_choice(args, settings)
    if folder == "cancel":
        return EXIT_USAGE
    attached = _attach_files(args, settings)
    if attached is None:
        return EXIT_USAGE
    company = Company(_services(settings, fake=args.fake, skip_planning=False,
                                demo=args.demo, mode=args.mode, style=style))
    template = args.template or ("auto" if args.fake and args.demo == "content"
                                 else "code_company")
    mode_kw = ({} if (args.mode, style) == ("project", "one_shot")
               else {"mode": args.mode, "style": style})
    if attached:
        mode_kw["attachments"] = attached
    report = company.start(args.goal, budget_usd=args.budget, template=template,
                           folder=folder, **mode_kw)
    _out(f"run_id: {report.run_id}")
    _out(f"Goal: {report.goal}")
    if not report.awaiting_approval:
        if report.proposal is not None:
            # A small job (settings.auto_approve_small): the system approved the org chart
            # and the run went on inside start(). Show the team that did the work.
            _out("Small job: the org chart was approved automatically, no approval needed.")
            _print_proposal(report)
        else:
            _out("The run ended before the org chart reached the approval gate.")
        _print_final(report)
        return _exit_code(report)

    _print_proposal(report)
    _print_forecast(company.services, report.run_id)
    note = ""
    answer: bool | None = None
    if args.yes:
        answer = True
        _out("Approved with --yes.")
    elif _stdin_is_tty():
        # None: stdin closed (EOF), e.g. NUL on Windows reports as a TTY. Not a rejection.
        answer = _ask_yes_no("Approve this org chart? [y/N] ")
        if answer is False:
            note = "rejected at the CLI prompt"
    if answer is not None:
        approved = answer
    else:
        fake = _fake_flags(args)
        _out("No terminal to ask for approval. Approve (or reject) later with:")
        _out(f"  aicorp approve {report.run_id}{fake}")
        _out(f"  aicorp approve {report.run_id}{fake} --reject")
        return EXIT_OK

    report = company.approve(report.run_id, approved=approved, note=note)
    report = _meeting_loop(company, report, skip=args.yes or args.skip_meetings,
                           flags=_fake_flags(args))
    if report.pending is not None:
        return EXIT_OK
    _print_final(report)
    return _exit_code(report)


def _cmd_approve(args: argparse.Namespace, settings: Settings) -> int:
    # Planning already happened in `aicorp run`, so the scripted CEO skips propose_org.
    company = Company(_services(settings, fake=args.fake, skip_planning=True,
                                demo=args.demo, **_mode_kw(settings, args.run_id)))
    current = company.report(args.run_id)
    if not current.awaiting_approval:
        _err(f"run {args.run_id} is not awaiting approval (status: {current.status})")
        return EXIT_USAGE
    report = company.approve(args.run_id, approved=not args.reject, note=args.note)
    _out(f"run_id: {report.run_id}")
    _out("Rejected." if args.reject else "Approved.")
    report = _meeting_loop(company, report, skip=args.skip_meetings,
                           flags=_fake_flags(args))
    if report.pending is not None:
        return EXIT_OK
    _print_final(report)
    return _exit_code(report)


def _cmd_kill(args: argparse.Namespace, settings: Settings) -> int:
    services = _offline_services(settings)
    run = services.store.get_run(args.run_id)
    if run.status in TERMINAL_STATUSES:
        _out(f"Run {args.run_id} already ended (status: {run.status}); nothing to kill.")
        return EXIT_OK
    services.killswitch.engage(args.run_id, actor_id="owner", reason=args.reason)
    _out(f"Kill switch engaged for run {args.run_id} (reason: {args.reason}).")
    _out("The run stops before its next LLM or tool call.")
    return EXIT_OK


def _cmd_events(args: argparse.Namespace, settings: Settings) -> int:
    try:
        types = [EventType(t) for t in args.type] if args.type else None
    except ValueError as exc:
        _err(f"{exc}. Known types: {', '.join(t.value for t in EventType)}")
        return EXIT_USAGE
    services = _offline_services(settings)
    store = services.store
    store.get_run(args.run_id)  # NotFound -> exit 2
    names = _AgentNames(services, args.run_id)
    printer = _print_event_json if args.json else _print_event_line

    if not args.follow:
        for event in store.events.query(args.run_id, types=types):
            printer(event, names)
        return EXIT_OK

    last_seq = 0

    def finished() -> bool:
        return store.get_run(args.run_id).status in TERMINAL_STATUSES

    def show(event: Event) -> None:
        nonlocal last_seq
        last_seq = max(last_seq, event.seq or 0)
        if types is None or event.type in types:
            printer(event, names)

    try:
        for event in store.events.subscribe(args.run_id, stop=finished):
            show(event)
        # Drain anything appended between the last poll and the terminal status.
        for event in store.events.query(args.run_id, after_seq=last_seq):
            show(event)
    except KeyboardInterrupt:
        pass
    return EXIT_OK


# ---- V4 (bodies live in the streams' modules; cli.py stays frozen) -------------


def _cmd_serve(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.api.server import cli_serve

    return cli_serve(args, settings)


def _cmd_replay(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.bus.replay import cli_replay

    return cli_replay(args, settings)


# ---- wiring -------------------------------------------------------------------


def _services(settings: Settings, *, fake: bool, skip_planning: bool = False,
              demo: str = "todo", mode: str = "project", style: str = "one_shot") -> Services:
    """Real components. fake=True swaps in the scripted demo LLM (`demo`: todo or
    shortener) and prices every role on the fake model, so the org chart and cost report
    do not claim a real model. `demo` is ignored without fake."""
    if not fake:
        return build_services(settings, llm=None)
    from aicorp.demo import build_content_demo_llm, build_demo_llm, build_v2_demo_llm

    for role in list(settings.role_models):
        settings.role_models[role] = FAKE_MODEL
    # Work modes: the scripted companies for "complete tasks" and "in versions".
    if mode == "tasks":
        from aicorp.demo.tasks_script import build_tasks_demo_llm

        return build_services(settings, llm=build_tasks_demo_llm(skip_planning=skip_planning))
    if (str(getattr(settings, "factory", "auto")).lower() == "on" and demo == "todo"
            and style == "one_shot"):
        # Software factory demo (AICORP_FACTORY=on): three tasks on branches, a review
        # rejection, a merge conflict the fixer resolves.
        from aicorp.demo.factory_script import build_factory_demo_llm

        return build_services(settings,
                              llm=build_factory_demo_llm(skip_planning=skip_planning))
    if style == "versions":
        from aicorp.demo.versions_script import build_versions_demo_llm

        return build_services(settings,
                              llm=build_versions_demo_llm(skip_planning=skip_planning))
    if demo == "content":
        return build_services(settings,
                              llm=build_content_demo_llm(skip_planning=skip_planning))
    if demo == "shortener":
        # The one-run V2 demo is calibrated for a $0.50 cap without meetings (the speech
        # of three meetings would push it past the cap before the tester runs).
        settings.meeting_triggers = []
        return build_services(settings, llm=build_v2_demo_llm(skip_planning=skip_planning))
    return build_services(settings, llm=build_demo_llm(skip_planning=skip_planning))


# Public names for the V4 API (api/runner.py builds services exactly like the CLI).
services_for = _services


def _offline_services(settings: Settings) -> Services:
    """For kill and events: no LLM is called, so never build a provider client."""
    from aicorp.runtime.fake_llm import FakeLLM

    return build_services(settings, llm=FakeLLM())


class _AgentNames:
    """agent id -> name, refreshed when an unknown id shows up (agents hired mid-follow)."""

    def __init__(self, services: Services, run_id: str) -> None:
        self._store, self._run_id = services.store, run_id
        self._names: dict[str, str] = {}
        self._refresh()

    def _refresh(self) -> None:
        self._names = {a.id: a.name for a in self._store.list_agents(self._run_id)}

    def get(self, ident: str | None) -> str | None:
        if ident is None or ident in ("owner", "system"):
            return ident
        if ident not in self._names:
            self._refresh()
        return self._names.get(ident)


# ---- output -------------------------------------------------------------------


def _out(line: str = "") -> None:
    print(line)


def _err(line: str) -> None:
    print(line, file=sys.stderr)


def _safe_console() -> None:
    """Never crash on a character the Windows console code page cannot encode."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            pass


def _stdin_is_tty() -> bool:
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def _ask_yes_no(prompt: str) -> bool | None:
    """True/False from the owner's answer; None when stdin is closed (no one to ask)."""
    try:
        answer = input(prompt)
    except EOFError:
        _out("")
        return None
    return answer.strip().lower() in ("y", "yes")


def _exit_code(report: RunReport) -> int:
    return EXIT_OK if report.status == "finished" else EXIT_FAILED


def _usd(value: float) -> str:
    return f"${value:.4f}"


def _print_forecast(services: Services, run_id: str) -> None:
    """V6: the cost forecast under the proposed org chart (nothing when there is none)."""
    from aicorp.economics.forecast_cli import forecast_lines_for_run

    for line in forecast_lines_for_run(services, run_id):
        _out(line)


def _print_proposal(report: RunReport) -> None:
    proposal = report.proposal
    _out()
    _out("Proposed org chart")
    if proposal is None:
        _out("  (no proposal recorded)")
        return
    rows = [("name", "role", "budget", "tools")]
    rows += [(r.name, r.role, _usd(r.budget_usd), ", ".join(r.tools)) for r in proposal.roles]
    widths = [max(len(row[i]) for row in rows) for i in range(3)]
    for name, role, budget, tools in rows:
        _out(f"  {name:<{widths[0]}}  {role:<{widths[1]}}  {budget:>{widths[2]}}  {tools}")
    _out("  + ceo (reports to owner) and tester (protected, reports to owner) are added by the system")
    _out(f"Company cap: {_usd(report.cap_usd)}")
    _out()
    _out("Spec")
    _out(f"  {proposal.spec}")
    _out()
    _out("Acceptance criteria")
    for i, criterion in enumerate(proposal.acceptance_criteria, 1):
        _out(f"  {i}. {criterion}")
    _out(f"Test command: {proposal.test_command}")
    if proposal.rubric:  # V3: non-code deliverables are scored against this rubric
        _out("Rubric (the independent tester scores the deliverable against it)")
        for i, item in enumerate(proposal.rubric, 1):
            _out(f"  {i}. {item}")
    _out()


def _print_final(report: RunReport) -> None:
    _out()
    verdict = report.verdict
    if verdict is None:
        _out("Verdict: none (the tester did not run)")
    else:
        word = "PASSED" if verdict.passed else "FAILED"
        _out(
            f"Verdict: {word} (exit code {verdict.exit_code}, review "
            f"{'passed' if verdict.review_passed else 'failed'}, attempt {verdict.attempt})"
        )
        _out(f"  test command: {verdict.test_command}")
        if verdict.failures:
            _out("  failures:")
            for failure in verdict.failures:
                _out(f"    - {failure}")
        else:
            _out("  failures: none")
    status = f"Status: {report.status}"
    if report.failure_reason:
        status += f" ({report.failure_reason})"
    _out(status)
    _out()
    _out("Cost report")
    agents = report.spend_by_agent
    width = max([len(name) for name in agents] + [5])
    for name, usd in sorted(agents.items(), key=lambda kv: (-kv[1], kv[0])):
        _out(f"  {name:<{width}}  {_usd(usd)}")
    pct = (report.spent_usd / report.cap_usd * 100) if report.cap_usd else 0.0
    _out(f"  {'total':<{width}}  {_usd(report.spent_usd)} of {_usd(report.cap_usd)} cap ({pct:.1f}%)")
    _out()
    _out(f"Workspace: {report.workspace}")


# ---- events -------------------------------------------------------------------

_SECRET_KEY = re.compile(r"(api[_-]?key|secret|password|passwd|authorization|bearer|access[_-]?token)", re.I)
_SECRET_VALUE = re.compile(r"\b(sk-[A-Za-z0-9_\-]{8,}|gsk_[A-Za-z0-9]{8,}|AIza[0-9A-Za-z_\-]{20,})")


def redact(value: Any) -> Any:
    """Mask secret-looking keys and values (payloads should never carry secrets; this is
    the belt to that brace)."""
    if isinstance(value, dict):
        return {
            k: ("***" if isinstance(k, str) and _SECRET_KEY.search(k) else redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return _SECRET_VALUE.sub("***", value)
    return value


def _short(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def summarize_payload(payload: dict[str, Any], limit: int = 120) -> str:
    parts = [f"{k}={_short(v, 40)}" for k, v in redact(payload).items()]
    return _short(" ".join(parts), limit) if parts else ""


def format_event(event: Event, names: Callable[[str | None], str | None]) -> str:
    actor = names(event.actor_id) or event.actor_id
    target = "-"
    if event.target_id:
        target = names(event.target_id) or event.target_id
    ts = event.ts.strftime("%H:%M:%S")
    line = f"{event.seq or 0:>5}  {ts}  {event.type.value:<18}  {actor:<10}  {target:<10}"
    summary = summarize_payload(event.payload)
    return f"{line}  {summary}" if summary else line


def _print_event_line(event: Event, names: _AgentNames) -> None:
    _out(format_event(event, names.get))


def _print_event_json(event: Event, names: _AgentNames) -> None:
    data = event.model_dump(mode="json")
    data["payload"] = redact(data["payload"])
    data["actor_name"] = names.get(event.actor_id)
    _out(json.dumps(data, default=str))


if __name__ == "__main__":
    raise SystemExit(main())


# ---- V2 commands (thin wrappers; logic lives in templates_store / evals.runner) ----------


def _cmd_org(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.roles.templates_store import org_tree

    services = _offline_services(settings)
    services.store.get_run(args.run_id)  # NotFound -> exit 2
    _out(org_tree(services, args.run_id))
    return EXIT_OK


def _cmd_save_template(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.roles.templates_store import save_template

    services = _offline_services(settings)
    run = services.store.get_run(args.run_id)
    if run.status != "finished":
        _err(f"only finished runs can be saved as templates (status: {run.status})")
        return EXIT_USAGE
    save_template(services, args.run_id, args.name, force=args.force)
    _out(f"Saved template {args.name!r} from run {args.run_id}"
         + (" (overwrote the previous one)." if args.force else "."))
    _out(f"Use it with: aicorp run \"<goal>\" --template {args.name}")
    return EXIT_OK


def _cmd_templates(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.roles.templates_store import template_library

    services = _offline_services(settings)
    source_run = {r["name"]: r["source_run_id"] for r in services.store.list_templates()}
    for t in template_library(services):
        kind = "built-in" if t.get("builtin") else "saved"
        seats = ", ".join(r if isinstance(r, str) else str(r.get("name", "")) for r in t.get("roles", []))
        src = f", from run {source_run[t['name']]}" if t["name"] in source_run else ""
        _out(f"{t['name']}  ({kind}{src}; {t.get('domain', 'code')}; seats: {seats})")
    return EXIT_OK


def _cmd_eval(args: argparse.Namespace, settings: Settings) -> int:
    from pathlib import Path

    from aicorp.evals.runner import format_results, run_evals

    results = run_evals(settings, tasks_dir=Path(args.tasks_dir), names=args.task,
                        fake=args.fake)
    _out(format_results(results))
    return EXIT_OK if results and all(r.passed for r in results) else EXIT_FAILED


def _cmd_eval_results(args: argparse.Namespace, settings: Settings) -> int:
    from aicorp.evals.runner import format_results

    services = _offline_services(settings)
    _out(format_results(services.store.list_eval_results(args.eval_run)))
    return EXIT_OK


# ---- V3: meetings (the owner's seat) ------------------------------------------------


def _print_meeting(pending: dict[str, Any]) -> None:
    _out()
    _out(f"Meeting ({pending.get('trigger', '?')}), round {pending.get('round', '?')} of "
         f"{pending.get('max_rounds', '?')}")
    if pending.get("agenda"):
        _out(f"Agenda: {pending['agenda']}")
    for line in pending.get("transcript") or []:
        _out(f"  [{line.get('round', '?')}] {line.get('speaker', '?')}: {line.get('text', '')}")


def _fake_flags(args: argparse.Namespace) -> str:
    """' --fake [--demo X]' to repeat in printed follow-up commands, or ''."""
    if not getattr(args, "fake", False):
        return ""
    return " --fake" + (f" --demo {args.demo}" if args.demo != "todo" else "")


def _meeting_loop(company: Company, report: RunReport, *, skip: bool,
                  flags: str = "") -> RunReport:
    """Answer meeting seats until the run ends or needs the owner. skip=True skips every
    seat; a TTY asks; otherwise print the `aicorp say` commands and return (pending set)."""
    while report.pending is not None and report.pending.get("kind") == "meeting":
        _print_meeting(report.pending)
        if skip:
            _out("  (owner skips)")
            report = company.respond(report.run_id, {"skip": True})
            continue
        if _stdin_is_tty():
            try:
                text = input("Your turn (empty = skip): ").strip()
            except EOFError:  # stdin closed: no one is there, so leave the seat open
                _out("")
            else:
                report = company.respond(report.run_id,
                                         {"say": text} if text else {"skip": True})
                continue
        _out("The meeting is waiting for you. Answer with:")  # runs from before work modes
        _out(f'  aicorp say {report.run_id} "your words"{flags}')
        _out(f"  aicorp say {report.run_id} --skip{flags}")
        return report
    _print_review(report, flags)
    return report


def _print_review(report: RunReport, flags: str = "") -> None:
    """Work modes: say how to answer a version / tasks checkpoint."""
    p = report.pending or {}
    if p.get("kind") == "version_review":
        _out(f"Version {int(p.get('index', 0)) + 1} of {p.get('total')} ({p.get('name')}) is "
             f"ready: {p.get('summary') or 'see the workspace'}")
        _out(f"  aicorp review {report.run_id} --continue [--note \"feedback\"]{flags}"
             f"   (build {p.get('next_name')})")
        _out(f"  aicorp review {report.run_id} --stop{flags}")
    elif p.get("kind") == "tasks_review":
        _out(f"Tasks finished: {p.get('passed')} passed, {p.get('failed')} failed.")
        for task in p.get("tasks") or []:
            _out(f"  {task.get('id')}  {task.get('status'):7}  {task.get('title')}")
        _out(f'  aicorp review {report.run_id} --add "more tasks"{flags}')
        _out(f"  aicorp review {report.run_id} --finish{flags}")


def _mode_kw(settings: Settings, run_id: str) -> dict[str, str]:
    from aicorp.runtime import modes

    try:
        wm = modes.work_mode(_offline_services(settings), run_id)
    except Exception:  # noqa: BLE001 - unknown run: the command reports it next
        return {}
    return {"mode": wm.mode, "style": wm.style}


def _cmd_review(args: argparse.Namespace, settings: Settings) -> int:
    company = Company(_services(settings, fake=args.fake, skip_planning=True,
                                **_mode_kw(settings, args.run_id)))
    current = company.report(args.run_id)
    kind = (current.pending or {}).get("kind")
    if args.go or args.stop:
        if kind != "version_review":
            _err(f"run {args.run_id} is not waiting for a version review")
            return EXIT_USAGE
        answer: dict[str, Any] = {"continue": bool(args.go), "note": args.note}
    else:
        if kind != "tasks_review":
            _err(f"run {args.run_id} is not waiting for a tasks review")
            return EXIT_USAGE
        answer = {"add": args.add} if args.add else {"finish": True}
    report = company.respond(args.run_id, answer)
    if report.pending is not None:
        _print_review(report, " --fake" if args.fake else "")
        return EXIT_OK
    _print_final(report)
    return _exit_code(report)


def _cmd_say(args: argparse.Namespace, settings: Settings) -> int:
    # Planning already happened, so a scripted CEO skips propose_org (as in approve).
    company = Company(_services(settings, fake=args.fake, skip_planning=True,
                                demo=args.demo))
    current = company.report(args.run_id)
    if current.pending is None or current.pending.get("kind") != "meeting":
        _err(f"run {args.run_id} is not waiting in a meeting (status: {current.status})")
        return EXIT_USAGE
    text = (args.text or "").strip()
    answer = {"skip": True} if args.skip or not text else {"say": text}
    report = company.respond(args.run_id, answer)
    _out("Skipped." if "skip" in answer else "Said.")
    report = _meeting_loop(company, report, skip=args.skip_meetings,
                           flags=_fake_flags(args))
    if report.pending is not None:
        return EXIT_OK
    _print_final(report)
    return _exit_code(report)


offline_services = _offline_services  # V4: services that never call an LLM
