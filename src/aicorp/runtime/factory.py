"""Software factory (docs/software-factory.md).

Medium and large coding projects run as a factory: the CEO plans a task graph (with
dependencies and file claims), code hands ready tasks to builders, each task is built on
its own git branch and worktree, tested, reviewed and merged. Small runs keep the
one-builder path. A run is a factory run when its log has a `run.factory` event (written
once by ceo_plan), so every later step asks `is_factory` instead of re-deciding.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

from pydantic import BaseModel

from aicorp.models.events import EventType
from aicorp.models.handoffs import TaskHandoff
from aicorp.models.memos import Memo
from aicorp.models.org import SYSTEM, AgentSpec

if TYPE_CHECKING:
    from aicorp.models.handoffs import MergeReport
    from aicorp.runtime.modes import WorkMode
    from aicorp.runtime.tasks import Task
    from aicorp.services import Services
    from aicorp.workspace.manager import Workspace

FACTORY_PLAN_RULES = (
    "Split the work into 2-12 tasks a single engineer can each finish in one sitting.\n"
    "Each task: a title, a spec precise enough to test, acceptance criteria, depends_on "
    "(ids T1, T2... by position in your list; only real dependencies) and files (the paths "
    "or globs it will change).\n"
    "Tasks that share files must depend on each other. Put shared foundations (project "
    "setup, data model) first."
)


def decide(services: Services, size: str | None, wm: WorkMode) -> bool:
    """Should this run work as a factory? Only one-shot code projects can; the setting
    `factory` is auto (medium and large jobs), on (every such run, also untriaged fake
    model runs) or off."""
    setting = str(getattr(services.settings, "factory", "auto") or "auto").lower()
    if setting == "off" or wm.mode != "project" or wm.style != "one_shot":
        return False
    if setting == "on":
        return True
    return size in ("medium", "large")


def mark(services: Services, run_id: str, size: str | None) -> None:
    if not is_factory(services, run_id):
        services.store.events.emit(run_id, EventType.RUN_FACTORY, SYSTEM,
                                   payload={"size": size or "untriaged"})


def is_factory(services: Services, run_id: str) -> bool:
    return bool(services.store.events.query(run_id, types=[EventType.RUN_FACTORY]))


def task_workspace(services: Services, run_id: str, task_id: str) -> Workspace:
    """The task's own worktree on branch task/<task_id> (created on first use)."""
    return services.workspaces.task_workspace(run_id, task_id)


def agent_task(services: Services, run_id: str, agent_id: str) -> Task | None:
    """The factory task this agent is working on (building first, then one waiting for
    its test, review or merge), or None."""
    from aicorp.runtime import tasks as tasks_mod

    mine = [t for t in tasks_mod.board(services, run_id)
            if t.assignee_id == agent_id and t.status in tasks_mod.IN_PROGRESS]
    mine.sort(key=lambda t: t.status != "assigned")
    return mine[0] if mine else None


def workspace_for(services: Services, run_id: str, agent_id: str) -> Workspace:
    """Where this agent works: its task's worktree in a factory run, else the project."""
    if is_factory(services, run_id):
        task = agent_task(services, run_id, agent_id)
        if task is not None:
            return task_workspace(services, run_id, task.id)
    return services.workspaces.get(run_id)


STOP_RULES = ("Stop and hand off when: your tests pass (call task_done), you are blocked "
              "(ask_question), or you have tried the same fix twice.")


def task_memo_body(task: Task, *, branch: str, note: str = "", by: str = "") -> str:
    criteria = "\n".join(f"- {c}" for c in task.acceptance_criteria) or "- (none given)"
    files = ", ".join(task.files) or "(not listed: keep to this task's scope)"
    body = (f"Task {task.id}: {task.title}\n\n{task.spec}\n\nAcceptance criteria:\n{criteria}"
            f"\n\nYou are on branch {branch} in your own copy of the project; only change "
            f"this task's files: {files}. Build it with tests and run them, then call "
            f"task_done(task_id=\"{task.id}\", summary=...). The independent tester tests "
            f"it, reviewers check the change, and the factory merges it.\n\n{STOP_RULES}")
    if note.strip():
        body += f"\n\nNote from {by or 'the CEO'}: {note.strip()}"
    return body


def _busy_builders(board: list[Task]) -> set[str]:
    from aicorp.runtime import tasks as tasks_mod

    return {t.assignee_id for t in board if t.status in tasks_mod.IN_PROGRESS
            and t.assignee_id}


def assign(services: Services, run_id: str, task: Task, target: AgentSpec, *,
           by: AgentSpec | None = None, note: str = "") -> None:
    """Give `task` to `target`: a todo task only when it is ready and the worker pool has
    room; a task already being built can be handed to another builder (the branch and
    its work stay). Creates the worktree and sends the task memo. ValueError says why
    not."""
    from aicorp.runtime import tasks as tasks_mod

    board = tasks_mod.board(services, run_id)
    if task.status == "todo":
        reason = tasks_mod.blocked_reason(board, task.id)
        if reason:
            raise ValueError(f"task {task.id} cannot start yet: {reason}")
        busy = sum(1 for t in board if t.status in tasks_mod.IN_PROGRESS)
        limit = int(services.settings.factory_max_parallel)
        if busy >= limit:
            raise ValueError(f"the worker pool is full ({busy} in progress)")
    elif task.status != "assigned":
        raise ValueError(f"task {task.id} is {task.status}; it cannot be assigned now")
    if target.id in _busy_builders(board) and task.assignee_id != target.id:
        raise ValueError(f"{target.name} is already working on another task")
    branch = f"task/{task.id}"
    task_workspace(services, run_id, task.id)
    services.store.events.emit(run_id, EventType.TASK_ASSIGNED, by.id if by else SYSTEM,
                               payload={"task_id": task.id, "agent_id": target.id,
                                        "agent_name": target.name, "branch": branch,
                                        "by": by.name if by else "factory"})
    services.store.send_memo(Memo(
        run_id=run_id, kind="task", from_id=by.id if by else SYSTEM, to_id=target.id,
        subject=f"Task {task.id}: {task.title}"[:200],
        body=task_memo_body(task, branch=branch, note=note, by=by.name if by else "")))


def idle_builders(services: Services, run_id: str, board: list[Task]) -> list[AgentSpec]:
    busy = _busy_builders(board)
    return [a for a in services.store.list_agents(run_id)
            if a.status != "retired" and not a.protected and a.role in ("builder", "fixer")
            and "task_done" in a.tools and a.id not in busy]


def auto_assign(services: Services, run_id: str, *,
                ready: Callable[[Task], bool] | None = None) -> list[str]:
    """Hand ready tasks to free builders while the worker pool has room. Returns the task
    ids assigned, in board order. `ready` narrows which ready tasks may start (the
    dispatcher waits for a task's acceptance tests, so the builder gets them)."""
    from aicorp.runtime import tasks as tasks_mod

    out: list[str] = []
    while True:
        board = tasks_mod.board(services, run_id)
        busy = sum(1 for t in board if t.status in tasks_mod.IN_PROGRESS)
        if busy >= int(services.settings.factory_max_parallel):
            return out
        ready_now = [t for t in tasks_mod.ready_tasks(board) if ready is None or ready(t)]
        free = idle_builders(services, run_id, board)
        if not ready_now or not free:
            return out
        assign(services, run_id, ready_now[0], free[0])
        out.append(ready_now[0].id)


def handoff(services: Services, run_id: str, model: BaseModel, *, from_id: str,
            to_id: str) -> None:
    """Log a typed hand-over (models/handoffs.py) as a `handoff` event."""
    data = model.model_dump(mode="json")
    services.store.events.emit(run_id, EventType.HANDOFF, from_id, target_id=to_id,
                               payload={"schema": type(model).__name__, "from_id": from_id,
                                        "to_id": to_id, "task_id": data.get("task_id"),
                                        "data": data})


def _role_id(services: Services, run_id: str, role: str) -> str:
    agent = next((a for a in services.store.list_agents(run_id) if a.role == role), None)
    return agent.id if agent else SYSTEM


def task_done_handoff(services: Services, run_id: str, builder: AgentSpec,
                      h: TaskHandoff) -> None:
    """The builder's TaskHandoff to the tester. Low confidence or open questions also
    reach the CEO now, while the test runs (the test is not delayed)."""
    handoff(services, run_id, h, from_id=builder.id, to_id=_role_id(services, run_id, "tester"))
    if h.confidence == "low" or h.questions:
        ceo = _role_id(services, run_id, "ceo")
        if ceo != SYSTEM:
            lines = [f"{builder.name} handed over task {h.task_id} with "
                     f"{h.confidence} confidence."]
            if h.assumptions:
                lines.append("Assumptions:\n" + "\n".join(f"- {a}" for a in h.assumptions))
            if h.questions:
                lines.append("Questions:\n" + "\n".join(f"- {q}" for q in h.questions))
            lines.append("The tester is testing it now. If an assumption is wrong, answer "
                         "with answer_question (update_spec=true changes the task's spec).")
            services.store.send_memo(Memo(
                run_id=run_id, kind="question", from_id=builder.id, to_id=ceo,
                subject=f"Check task {h.task_id}: {h.confidence} confidence"[:200],
                body="\n\n".join(lines)))


def factory_brief(goal: str, board_lines: str) -> str:
    """The CEO's first memo in a factory run. Code assigns tasks; the CEO handles what
    code cannot: questions, escalations, splitting or re-assigning stuck tasks."""
    return (f"Goal: {goal}\n\nThe task board:\n{board_lines}\n\nThe factory hands each "
            "ready task to a free builder on its own branch, tests it, has it reviewed and "
            "merges it; you do not need to assign tasks. You will hear from builders who "
            "have a question about the spec, and about tasks that are stuck. Answer with "
            "answer_question, from the goal and the brief; if only the owner could settle it, "
            "pick the most reasonable option, add it to the spec and say so. "
            "Re-assign a stuck task with assign_task, or split it with "
            "add_tasks. The project is done when every task is merged and the final test "
            "passes.")


# -- Merge (Task 8): each reviewed task merges into the project's main branch --

_MERGE_LOCKS: dict[str, threading.Lock] = {}
_MERGE_LOCKS_GUARD = threading.Lock()
_MARKER = re.compile(r"^<{7}( |$)", re.M)


def _merge_lock(run_id: str) -> threading.Lock:
    with _MERGE_LOCKS_GUARD:
        return _MERGE_LOCKS.setdefault(run_id, threading.Lock())


def ensure_main_branch(services: Services, run_id: str) -> None:
    """Factory runs merge into `main`: a fresh repo still on git's old default `master`
    is renamed (an existing `main` is left alone)."""
    ws = services.workspaces.get(run_id)
    if ws.current_branch() == "master" and ws.branch_sha("main") is None:
        ws.rename_branch("main")


def _with_markers(ws: Workspace, ref: str, base: str | None = None) -> list[str]:
    """Files with conflict markers in `ref`; with `base`, only files `ref` changed since
    it left `base` (a fixture about merges already on main never blocks a task)."""
    changed = set(ws.changed_files(base, ref)) if base else None
    files = []
    for path, text in ws.tree_blobs(ref):
        if changed is not None and path not in changed:
            continue
        if _MARKER.search(text) and re.search(r"^>{7}( |$)", text, re.M):
            files.append(path)
    return sorted(files)


def awaiting_merge_approval(services: Services, run_id: str) -> list[str]:
    from aicorp.runtime import tasks as tasks_mod

    return [t.id for t in tasks_mod.board(services, run_id)
            if t.status == "merging" and t.merge_requested]


def decide_merge(services: Services, run_id: str, task_id: str, *, approve: bool,
                 note: str = "") -> None:
    """The owner's answer to a merge request. A send-back counts as an attempt and the
    note reaches the task's builder."""
    from aicorp.runtime import tasks as tasks_mod

    task = tasks_mod.get_task(services, run_id, task_id)
    if task is None or task.status != "merging" or not task.merge_requested:
        raise ValueError(f"task {task_id} is not waiting for a merge approval")
    note = (note or "").strip()[:2000]
    services.store.events.emit(run_id, EventType.TASK_MERGE_DECIDED, "owner", payload={
        "task_id": task_id, "approve": bool(approve), "note": note})
    after = tasks_mod.get_task(services, run_id, task_id)
    if not approve and after is not None and after.status == "assigned" and after.assignee_id:
        services.store.send_memo(Memo(
            run_id=run_id, kind="review", from_id=SYSTEM, to_id=after.assignee_id,
            subject=f"Task {task_id}: the owner sent it back",
            body=(f"The owner did not merge task {task_id}: {note or '(no note)'}\n\nChange "
                  f"it on your branch, run the tests, then call task_done(task_id="
                  f"\"{task_id}\", ...) again.")[:4000]))


def _fixer(services: Services, run_id: str, task: Task) -> AgentSpec | None:
    """An idle fixer seat, else the task's own builder."""
    from aicorp.runtime import tasks as tasks_mod

    board = tasks_mod.board(services, run_id)
    free = [a for a in idle_builders(services, run_id, board) if a.role == "fixer"]
    if free:
        return free[0]
    return services.store.get_agent(task.assignee_id) if task.assignee_id else None


def _send_to_fixer(services: Services, run_id: str, task: Task, files: list[str],
                   why: str) -> None:
    fixer = _fixer(services, run_id, task)
    services.store.events.emit(run_id, EventType.TASK_CONFLICT, SYSTEM, payload={
        "task_id": task.id, "files": files, "fixer_id": fixer.id if fixer else None,
        "fixer_name": fixer.name if fixer else None})
    if fixer is None:
        return
    listed = "\n".join(f"- {f}" for f in files)
    services.store.send_memo(Memo(
        run_id=run_id, kind="task", from_id=SYSTEM, to_id=fixer.id,
        subject=f"Task {task.id}: resolve a merge conflict"[:200],
        body=(f"Task {task.id} ({task.title}) cannot merge: {why}\n{listed}\n\nYou are on "
              f"branch task/{task.id} in the task's own copy. Edit these files so both "
              f"changes work together and no conflict markers (<<<<<<<, =======, >>>>>>>) "
              f"are left, run the tests, then call task_done(task_id=\"{task.id}\", "
              f"summary=...).\n\n{STOP_RULES}")[:4000]))


def _publish(services: Services, run_id: str, task: Task, main: Workspace,
             branch: str) -> tuple[int | None, str]:
    """Push the task branch, open its PR, push main (GitHub then marks the PR merged).
    (pr_number, note); errors only go in the note: the local merge stands."""
    from aicorp.redact import find_secrets, redact

    repos = services.repos
    try:
        if repos is None or not repos.enabled:
            return None, ""
        repo = repos._project_repo(run_id)
        if not repo:
            return None, ""
        leaks = [p for p, text in main.tree_blobs("HEAD") if find_secrets(text)]
        if leaks:
            return None, f"not pushed: secret-looking content in {', '.join(leaks[:5])}"
        backend = repos._backend()
        git_dir = str(main._common_dir())
        title = f"{task.id}: {task.title}"[:200]
        body = redact(f"{task.summary}\n\n{task.spec}")[:8000]
        sha = backend.push(repo, branch, git_dir)
        services.store.events.emit(run_id, EventType.REPO_PUSHED, SYSTEM, payload={
            "repo": repo, "branch": branch, "sha": sha, "by": "factory"})
        pr = backend.open_pr(repo, branch, title, body)
        services.store.events.emit(run_id, EventType.REPO_PR_OPENED, SYSTEM, payload={
            "repo": repo, "pr": pr.number, "branch": branch, "head_sha": pr.head_sha,
            "title": title, "url": pr.url})
        main_branch = main.current_branch() or "main"
        sha = backend.push(repo, main_branch, git_dir)
        services.store.events.emit(run_id, EventType.REPO_PUSHED, SYSTEM, payload={
            "repo": repo, "branch": main_branch, "sha": sha, "by": "factory"})
        return pr.number, ""
    except Exception as exc:  # noqa: BLE001
        return None, f"GitHub: {redact(str(exc))[:200]}"


def merge_task(services: Services, run_id: str, task_id: str) -> MergeReport | None:
    """Merge one `merging` task into the project's branch. None while the owner's merge
    approval is pending. A conflict (or conflict markers left in the branch) sends the
    task to a fixer seat, else back to its builder. Halted when the kill switch is on."""
    from aicorp.errors import Halted
    from aicorp.models.handoffs import MergeReport
    from aicorp.runtime import tasks as tasks_mod

    if services.killswitch.is_engaged(run_id):
        raise Halted("killswitch")
    task = tasks_mod.get_task(services, run_id, task_id)
    if task is None or task.status != "merging":
        raise ValueError(f"task {task_id} is not waiting to merge")
    if services.settings.factory_merge_approval and not task.merge_approved:
        if not task.merge_requested:
            services.store.events.emit(run_id, EventType.TASK_MERGE_REQUESTED, SYSTEM,
                                       payload={"task_id": task_id, "title": task.title})
        return None
    branch = f"task/{task.id}"
    with _merge_lock(run_id):
        main = services.workspaces.get(run_id)
        wt = task_workspace(services, run_id, task.id)
        wt.commit("work in progress", author="system")
        # Merge exactly what was tested and reviewed: later edits in the worktree (e.g.
        # after a memo while the task was in review) stay on the branch, unmerged.
        target = task.commit or f"refs/heads/{branch}"
        markers = _with_markers(main, target, main.current_branch() or "main")
        if markers:
            _send_to_fixer(services, run_id, task, markers, "conflict markers are left in")
            return MergeReport(task_id=task.id, merged=False, conflicts=markers,
                               note="conflict markers left in the branch")
        res = main.merge(target, author="factory", message=f"Merge {task.id}: {task.title}")
        if res.sha is None and res.conflicts:
            wt.merge_into_worktree(main.current_branch() or "main")
            _send_to_fixer(services, run_id, task, res.conflicts,
                           "it conflicts with work already merged in")
            return MergeReport(task_id=task.id, merged=False, conflicts=res.conflicts,
                               note="merge conflict")
        sha = res.sha or main.head_sha()
        pr_number, note = _publish(services, run_id, task, main, branch)
        services.store.events.emit(run_id, EventType.TASK_MERGED, SYSTEM, payload={
            "task_id": task.id, "sha": sha, "pr_number": pr_number, "note": note,
            "tags": failure_tags(services, run_id, task.id)})
        report = MergeReport(task_id=task.id, merged=True, sha=sha, pr_number=pr_number,
                             note=note)
        handoff(services, run_id, report, from_id=SYSTEM, to_id=_role_id(services, run_id, "ceo"))
        main.remove_worktree(wt.root)
        return report


def merge_failed(services: Services, run_id: str, task_id: str, reason: str) -> None:
    """The merge itself broke (not a conflict): the task goes back for a fix instead of
    being retried forever."""
    from aicorp.runtime import tasks as tasks_mod

    task = tasks_mod.get_task(services, run_id, task_id)
    if task is not None and task.status == "merging":
        _send_to_fixer(services, run_id, task, [f"(merge error: {reason[:200]})"],
                       "the merge failed")


# -- Loops (Task 9): a repeat detector and a turn cap escalate a stuck task --

ESCALATION_LEVELS = ("ceo", "owner")
_HEX = re.compile(r"\b(0x)?[0-9a-f]{7,}\b", re.I)
_NUM = re.compile(r"\d+")


def fingerprint(failures: list[str]) -> str:
    """The same failure modulo line numbers, counts and hex ids."""
    import hashlib

    norm = sorted(_NUM.sub("N", _HEX.sub("H", str(f).strip())) for f in failures)
    return hashlib.sha1("\n".join(norm).encode("utf-8")).hexdigest()[:12]


def _failure_events(services: Services, run_id: str, task_id: str) -> list[tuple[int, str]]:
    """(seq, fingerprint) of the task's failed verdicts and rejected reviews, in order."""
    from aicorp.runtime import tasks as tasks_mod

    out = []
    for e in services.store.events.query(run_id, types=[EventType.TASK_VERDICT,
                                                         EventType.TASK_REVIEWED]):
        p = e.payload or {}
        if p.get("task_id") != task_id:
            continue
        if e.type == EventType.TASK_VERDICT and not p.get("passed"):
            out.append((e.seq or 0, fingerprint([str(f) for f in p.get("failures") or []])))
        elif e.type == EventType.TASK_REVIEWED and not p.get("approved"):
            out.append((e.seq or 0, fingerprint(tasks_mod._blockers(
                [dict(r) for r in p.get("reviews") or []]))))
    return out


def _turns_since(services: Services, run_id: str, agent_id: str, after_seq: int) -> int:
    """Agent turns (one agent_turn span each; a turn may make many LLM calls)."""
    return sum(1 for e in services.store.events.query(run_id, types=[EventType.SPAN_STARTED],
                                                      after_seq=after_seq)
               if e.actor_id == agent_id and (e.payload or {}).get("name") == "agent_turn")


def _escalate(services: Services, run_id: str, task: Task, level: str, reason: str,
              fp: str) -> None:
    services.store.events.emit(run_id, EventType.TASK_ESCALATED, SYSTEM, payload={
        "task_id": task.id, "level": level, "reason": reason, "fingerprint": fp})
    failures = "\n".join(f"- {f}" for f in task.failures) or "- (none recorded)"
    last = [e.payload.get("data") or {} for e in services.store.events.query(
        run_id, types=[EventType.HANDOFF]) if e.payload.get("schema") == "TaskHandoff"
        and e.payload.get("task_id") == task.id]
    handed = (f"\n\nThe builder's last hand-over: {last[-1].get('summary', '')}"
              if last else "")
    if level == "ceo":
        ceo = _role_id(services, run_id, "ceo")
        if ceo == SYSTEM:
            return
        services.store.send_memo(Memo(
            run_id=run_id, kind="status", from_id=SYSTEM, to_id=ceo,
            subject=f"Task {task.id} is stuck"[:200],
            body=(f"Task {task.id} ({task.title}), built by {task.assignee_name or '?'}, is "
                  f"stuck: {reason}.\n\nLatest failures:\n{failures}{handed}\n\nDo one of: "
                  f"assign_task it to another builder, add_tasks to split it into smaller "
                  f"tasks, or answer the builder with what it is missing.")[:4000]))
    else:
        services.store.events.emit(run_id, EventType.ALERT_RAISED, SYSTEM, payload={
            "kind": "task_escalated", "task_id": task.id, "reason": reason,
            "message": f"Task {task.id} ({task.title}) is still stuck after the CEO was "
                       f"told: {reason}. The team keeps working on other tasks."})


def alert_review_skipped(services: Services, run_id: str, task_id: str, reason: str) -> None:
    """A review that could not run lets the task through (it passed its tests); the owner
    is told, so an unreviewed merge is never silent."""
    services.store.events.emit(run_id, EventType.ALERT_RAISED, SYSTEM, payload={
        "kind": "review_skipped", "task_id": task_id, "reason": reason[:300],
        "message": f"Task {task_id} merges without a code review: {reason[:200]}."})


def check_loops(services: Services, run_id: str) -> list[str]:
    """Escalate in-progress tasks that repeat the same failure or use too many builder
    turns, one level up each time the problem comes back (CEO, then the owner). Returns
    the task ids escalated now."""
    from aicorp.runtime import tasks as tasks_mod

    cap = int(services.settings.factory_max_turns_per_task)
    out: list[str] = []
    for task in tasks_mod.board(services, run_id):
        if task.status not in tasks_mod.IN_PROGRESS:
            continue
        nxt = next((lv for lv in ESCALATION_LEVELS if lv not in task.escalations), None)
        if nxt is None:
            continue
        escalated = [e.seq or 0 for e in services.store.events.query(
            run_id, types=[EventType.TASK_ESCALATED]) if e.payload.get("task_id") == task.id]
        since = escalated[-1] if escalated else 0
        fails = _failure_events(services, run_id, task.id)
        repeat = next((fp for (s0, f0), (s1, fp) in zip(fails, fails[1:])
                       if f0 == fp and s1 > since), None)
        if repeat is not None:
            _escalate(services, run_id, task, nxt, "the same failure came back", repeat)
            out.append(task.id)
            continue
        if task.assignee_id:
            assigned = [e.seq or 0 for e in services.store.events.query(
                run_id, types=[EventType.TASK_ASSIGNED]) if e.payload.get("task_id") == task.id]
            start = max([since, *assigned[-1:]])
            turns = _turns_since(services, run_id, task.assignee_id, start)
            if turns > cap:
                _escalate(services, run_id, task, nxt, f"{turns} builder turns without "
                          f"finishing (limit {cap})", "")
                out.append(task.id)
    return out


# -- Learning loop (Task 11): failure tags from code signals only --

FAILURE_TAGS = ("spec_ignored", "wrong_assumption", "stuck_loop", "weak_test",
                "merge_conflict", "missing_package", "build_broken", "review_rejected")
_SPEC_WORDS = re.compile(r"acceptance|criteri|spec", re.I)


def failure_tags(services: Services, run_id: str, task_id: str) -> list[str]:
    """What went wrong on one task, from events (no LLM), in FAILURE_TAGS order."""
    found: set[str] = set()
    for e in services.store.events.query(run_id, types=[
            EventType.TASK_VERDICT, EventType.TASK_REVIEWED, EventType.TASK_CONFLICT,
            EventType.TASK_ESCALATED, EventType.TASK_SPEC_UPDATED]):
        p = e.payload or {}
        if p.get("task_id") != task_id:
            continue
        if e.type == EventType.TASK_VERDICT and not p.get("passed"):
            fails = [str(f) for f in p.get("failures") or []]
            if any("package does not exist" in f for f in fails):
                found.add("missing_package")
            if any(f.startswith(("build check failed", "lint check failed")) for f in fails):
                found.add("build_broken")
            hidden = [f for f in fails if f.startswith("hidden acceptance tests failed")]
            if hidden and len(hidden) == len(fails):
                found.add("weak_test")
        elif e.type == EventType.TASK_REVIEWED and not p.get("approved"):
            found.add("review_rejected")
            for r in p.get("reviews") or []:
                for c in r.get("comments") or []:
                    if c.get("severity") == "blocker" and _SPEC_WORDS.search(
                            str(c.get("text") or c.get("comment") or "")):
                        found.add("spec_ignored")
        elif e.type == EventType.TASK_CONFLICT:
            found.add("merge_conflict")
        elif e.type == EventType.TASK_ESCALATED and p.get("fingerprint"):
            found.add("stuck_loop")
        elif e.type == EventType.TASK_SPEC_UPDATED:
            found.add("wrong_assumption")
    return [t for t in FAILURE_TAGS if t in found]


def tag_counts(services: Services, run_id: str) -> dict[str, int]:
    """How many tasks of the run got each tag (tags with a zero count left out)."""
    from aicorp.runtime import tasks as tasks_mod

    counts: dict[str, int] = {}
    for task in tasks_mod.board(services, run_id):
        for tag in failure_tags(services, run_id, task.id):
            counts[tag] = counts.get(tag, 0) + 1
    return counts


def review_blockers(services: Services, run_id: str, limit: int = 20) -> list[str]:
    out: list[str] = []
    for e in services.store.events.query(run_id, types=[EventType.TASK_REVIEWED]):
        for r in (e.payload or {}).get("reviews") or []:
            for c in r.get("comments") or []:
                if c.get("severity") == "blocker":
                    text = " ".join(str(c.get("text") or c.get("comment") or "").split())
                    if text and text not in out:
                        out.append(text[:200])
    return out[:limit]


# -- The Factory panel (Task 12): GET /api/runs/{run_id}/factory --

def _task_costs(services: Services, run_id: str) -> dict[str, float]:
    """llm.call cost of each task's assignees while they held it."""
    holding: dict[str, str] = {}  # agent id -> task id
    costs: dict[str, float] = {}
    for e in services.store.events.query(run_id, types=[
            EventType.TASK_ASSIGNED, EventType.TASK_CONFLICT, EventType.TASK_MERGED,
            EventType.TASK_FAILED, EventType.LLM_CALL]):
        p = e.payload or {}
        tid = str(p.get("task_id") or "")
        if e.type == EventType.TASK_ASSIGNED and p.get("agent_id"):
            holding = {a: t for a, t in holding.items() if t != tid}
            holding[str(p["agent_id"])] = tid
        elif e.type == EventType.TASK_CONFLICT and p.get("fixer_id"):
            holding = {a: t for a, t in holding.items() if t != tid}
            holding[str(p["fixer_id"])] = tid
        elif e.type in (EventType.TASK_MERGED, EventType.TASK_FAILED):
            holding = {a: t for a, t in holding.items() if t != tid}
        elif e.type == EventType.LLM_CALL and e.actor_id in holding:
            task = holding[e.actor_id]
            costs[task] = costs.get(task, 0.0) + float(e.cost_usd or 0.0)
    return costs


def view(services: Services, run_id: str) -> dict:
    """The factory panel: the worker pool, every task card and the run's totals."""
    from aicorp.runtime import tasks as tasks_mod

    board = tasks_mod.board(services, run_id)
    costs = _task_costs(services, run_id)
    prs = {str(e.payload.get("branch")): str(e.payload.get("url") or "")
           for e in services.store.events.query(run_id, types=[EventType.REPO_PR_OPENED])}
    rejected = sum(1 for e in services.store.events.query(run_id, types=[EventType.TASK_REVIEWED])
                   if not (e.payload or {}).get("approved"))
    escalations = len(services.store.events.query(run_id, types=[EventType.TASK_ESCALATED]))
    max_attempts = tasks_mod.max_attempts(services, run_id)
    cards = []
    for t in board:
        branch = f"task/{t.id}"
        cards.append({
            "id": t.id, "title": t.title, "status": t.status, "depends_on": t.depends_on,
            "files": t.files, "assignee_name": t.assignee_name or "", "attempts": t.attempts,
            "max_attempts": max_attempts, "branch": branch,
            "blocked": tasks_mod.blocked_reason(board, t.id) if t.status == "todo" else None,
            "reviews": [{"specialty": str(r.get("specialty", "")),
                         "approved": bool(r.get("approved")),
                         "blockers": sum(1 for c in r.get("comments") or []
                                         if c.get("severity") == "blocker")}
                        for r in t.reviews],
            "merged_sha": t.merged_sha, "pr_number": t.pr_number,
            "pr_url": prs.get(branch) or None, "escalations": t.escalations,
            "tags": failure_tags(services, run_id, t.id),
            "cost_usd": round(costs.get(t.id, 0.0), 6),
            "failures": t.failures[:10], "merge_requested": t.merge_requested,
        })
    counts = tasks_mod.summary(board)
    return {
        "factory": is_factory(services, run_id),
        "pool": {"max": int(services.settings.factory_max_parallel),
                 "busy": sum(1 for t in board if t.status in tasks_mod.IN_PROGRESS)},
        "tasks": cards,
        "totals": {
            "todo": counts.get("todo", 0),
            "in_progress": sum(1 for t in board if t.status in tasks_mod.IN_PROGRESS),
            "passed": counts.get("passed", 0), "failed": counts.get("failed", 0),
            "retries": sum(t.attempts for t in board), "reviews_rejected": rejected,
            "escalations": escalations,
            "cost_usd": round(sum(c["cost_usd"] for c in cards), 6),
        },
    }
