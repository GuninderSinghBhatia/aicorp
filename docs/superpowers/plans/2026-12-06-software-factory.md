# Software Factory Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Medium and large coding runs work as a software factory: a planned task graph, one branch and worktree per task, real tests, specialist reviews, merges (PRs when GitHub is connected), loop limits with escalation, and a Factory panel, while small runs stay one builder.

**Architecture:** The factory is the existing tasks-mode task board (event-sourced, `runtime/tasks.py`) switched on for medium/large project runs, extended with dependencies, file claims, review and merge states. Each assigned task gets a git worktree of the run's repo on branch `task/<id>`; builders (Claude Code sessions or the classic tool loop) work only there. After the tester passes a task, reviewer calls judge its diff, and a code-only merge step merges it into the run's main branch (and opens and merges a PR when GitHub is connected). Every hand-over between roles is a typed pydantic model logged as a `handoff` event.

**Tech Stack:** Python 3.13, LangGraph, pydantic v2, git worktrees, pytest; vanilla JS UI with `node --test`.

**Spec:** the owner's upload "software-factory-features.md" (2026-12-06), copied to `docs/software-factory-features.md` in Task 1. Owner decisions on it (2026-12-06): process scales by job size (small = one builder + real tests + one review; medium/large = full factory); no Codex workers; Redis/Postgres/cloud are the separate plan `2026-12-06-cloud-stack.md`.

## Global Constraints

- Small runs (triage size `small`) keep today's flow exactly: one builder, no task board, no reviewers. Every factory step is skipped for them.
- Factory runs: triage size `medium` or `large`, project mode, one-shot style. Setting `factory` = `auto` (default) | `on` (every code project run, also fake-model runs; used by tests and the demo) | `off`.
- Retries: a task gets at most 2 fixes after its first attempt (`factory_max_fixes = 2`): 3 failed verdicts or rejected reviews in total fail it.
- Worker pool: at most `factory_max_parallel = 3` tasks in progress (assigned, testing, reviewing or merging) at once.
- Reviews: medium = 1 reviewer call covering security, tests, style and performance; large = 4 calls, one per specialty. A review approves when it has no `blocker` comment.
- Reviewer seats use a model different from every builder's model where the ladder allows (same rule as the tester).
- Agents never run git themselves: worktrees, merges and pushes are code. The Claude Code Bash allowlist does not change.
- No new runtime dependency. Windows paths: always `Path`, write text files with `newline="\n"`.
- Events are append-only; the board is derived from events with no I/O (as today).

## Review Focus

1. A task whose `depends_on` names an unknown id or forms a cycle: the planner's list must be rejected at proposal time with a clear message, never deadlock the board. (Task 1 test `test_proposal_rejects_cycle_and_unknown_dep`.)
2. A run resumed after a crash mid-task: the worktree must be re-attached (or re-created from the branch), not duplicated, and `git worktree add` must not fail on an existing path. (Task 3 test `test_task_workspace_is_idempotent`.)
3. Two tasks editing the same file that the planner did not list: the merge conflict must reach a fixer and the task re-tested; it must never merge with conflict markers. (Task 8 test `test_merge_conflict_goes_to_fixer`, `test_conflict_markers_never_merge`.)
4. A builder that keeps failing with the same error: escalation must fire once per level, not on every superstep. (Task 9 test `test_escalation_fires_once_per_level`.)
5. The kill switch during a merge or review: nothing merges after it is engaged. (Task 8 test `test_no_merge_after_killswitch`.)

---

## File Structure

- `docs/software-factory-features.md` — the owner's spec (copy).
- `src/aicorp/models/org.py` — `TaskPlan.depends_on`, `TaskPlan.files`.
- `src/aicorp/models/handoffs.py` (new) — typed hand-over models.
- `src/aicorp/models/events.py` — new event types.
- `src/aicorp/runtime/tasks.py` — board statuses, readiness, collision check.
- `src/aicorp/runtime/factory.py` (new) — factory switch, auto-assign, task workspaces, escalation, failure tags.
- `src/aicorp/workspace/manager.py` — worktree add/remove, merge, diff.
- `src/aicorp/roles/reviewers.py` (new) — reviewer prompts and `review_task`.
- `src/aicorp/roles/deps_check.py` (new) — "does this package exist" check.
- `src/aicorp/runtime/graph.py`, `runtime/dispatcher.py` — `task_review`, `task_merge` nodes, factory dispatch.
- `src/aicorp/runtime/claude_code_builder.py` — task worktree as cwd, HANDOFF block parsing.
- `src/aicorp/tools/task_tools.py`, `tools/workspace.py`, `tools/shell.py`, `tools/sandbox_tools.py`, `runtime/agent_turn.py` — use the agent's task workspace.
- `src/aicorp/api/app.py` — `GET /api/runs/{id}/factory`.
- `src/aicorp/ui/factory.js` (new) + `ui/app.js`, `ui/index.html`, `ui/styles.css` — Factory panel.
- `docs/software-factory.md` (new) — how it works + spec-vs-built table.
- Tests: `tests/test_factory_board.py`, `tests/test_factory_worktrees.py`, `tests/test_factory_handoffs.py`, `tests/test_factory_review.py`, `tests/test_factory_merge.py`, `tests/test_factory_loops.py`, `tests/test_factory_graph.py`, `tests/ui/factory.test.mjs`.

---

### Task 1: Task graph on the board (dependencies, file claims, new statuses)

**Files:**
- Create: `docs/software-factory-features.md` (copy of the upload)
- Modify: `src/aicorp/models/org.py` (`TaskPlan`), `src/aicorp/models/events.py`, `src/aicorp/runtime/tasks.py`, `src/aicorp/roles/ceo.py` (`check_mode_proposal`)
- Test: `tests/test_factory_board.py`

**Interfaces:**
- Produces:
  - `TaskPlan.depends_on: list[str] = []` (ids `T1`, `T2`… by the task's position in the proposal), `TaskPlan.files: list[str] = []` (paths the task expects to change; globs allowed, e.g. `src/api/*`).
  - Events: `TASK_REVIEWED = "task.reviewed"` (task_id, approved, reviews: list[dict], attempt), `TASK_MERGED = "task.merged"` (task_id, sha, pr_number|None), `TASK_CONFLICT = "task.conflict"` (task_id, files, fixer_id, fixer_name), `TASK_ESCALATED = "task.escalated"` (task_id, level: "ceo"|"owner", reason, fingerprint), `HANDOFF = "handoff"` (schema, from_id, to_id, task_id, data).
  - `task.added` payload gains `depends_on`, `files`, `factory: bool`.
  - `TaskStatus` adds `"reviewing"`, `"merging"`. For a task added with `factory=True`: passed verdict → `reviewing`; `task.reviewed` approved → `merging`, rejected → attempts+1 and `assigned` (or `failed` at max); `task.merged` → `passed`; `task.conflict` → `assigned` with the fixer as assignee (attempts unchanged). Non-factory tasks keep today's transitions.
  - `Task` gains `depends_on: list[str]`, `files: list[str]`, `factory: bool`, `reviews: list[dict]`, `merged_sha: str | None`, `escalations: list[str]`.
  - `IN_PROGRESS = ("assigned", "testing", "reviewing", "merging")`
  - `ready_tasks(board: list[Task]) -> list[Task]`: todo tasks whose every dependency is `passed` and whose `files` overlap no in-progress task's `files` (overlap = same path, or one matches the other with `fnmatch`). Board order.
  - `blocked_reason(board: list[Task], task_id: str) -> str | None`: `"waiting for T2"`, `"files busy: src/a.py (T3)"`, or None.
  - `validate_graph(tasks: list[TaskPlan]) -> None`: raises `ValueError` on an unknown id, a self-dependency or a cycle.

- [ ] **Step 1: Copy the spec** to `docs/software-factory-features.md` (verbatim from the upload).
- [ ] **Step 2: Write the failing tests**

```python
def test_dependent_task_not_ready_until_dependency_passed(): ...
    # T1, T2(depends_on=["T1"]) -> ready == [T1]; after T1 passed (factory: merged) -> ready == [T2]
def test_file_claims_block_overlapping_tasks():
    # T1 files ["src/api/*"] assigned; T2 files ["src/api/users.py"] todo -> not ready,
    # blocked_reason(board, "T2") == "files busy: src/api/users.py (T1)"
def test_factory_task_goes_through_review_and_merge():
    # factory=True: verdict passed -> "reviewing"; reviewed approved -> "merging"; merged -> "passed"
def test_rejected_review_counts_as_attempt():
    # max_attempts=3: two rejections -> assigned, attempts 2; third -> failed
def test_conflict_reassigns_to_fixer_without_attempt():
    # task.conflict(fixer_id="F") -> status assigned, assignee_id "F", attempts unchanged
def test_proposal_rejects_cycle_and_unknown_dep():
    # validate_graph([T1 dep T2, T2 dep T1]) raises ValueError("cycle: T1 -> T2 -> T1")
    # validate_graph([T1 dep T9]) raises ValueError("T1 depends on unknown T9")
def test_non_factory_tasks_unchanged():
    # existing tasks-mode transitions: passed verdict -> "passed"
```

- [ ] **Step 3: Run** `uv run pytest tests/test_factory_board.py -q` → FAIL.
- [ ] **Step 4: Implement** the model fields, events, board transitions, `ready_tasks`, `blocked_reason`, `validate_graph` (DFS), and call `validate_graph` from `check_mode_proposal` whenever `proposal.tasks` is non-empty. `add_task` writes `depends_on` (only ids that exist or will exist in the same proposal), `files` (max 20, each ≤ 200 chars) and `factory`.
- [ ] **Step 5: Run** `uv run pytest tests/test_factory_board.py tests/test_work_modes_tasks.py -q` → PASS.
- [ ] **Step 6: Commit** `git commit -m "Factory: task graph on the board (dependencies, file claims, review and merge states)"`

### Task 2: Factory switch and planning

**Files:**
- Create: `src/aicorp/runtime/factory.py`
- Modify: `src/aicorp/config.py`, `src/aicorp/runtime/graph.py` (`ceo_plan`, `_apply_org`), `src/aicorp/roles/ceo.py` (plan prompt), `src/aicorp/runtime/modes.py` (`tools_for_mode`)
- Test: `tests/test_factory_graph.py`

**Interfaces:**
- Consumes: Task 1 board API; `llm_router.run_size(services, run_id) -> "small"|"medium"|"large"`.
- Produces:
  - Settings: `factory: str = "auto"` (env `AICORP_FACTORY`), `factory_max_parallel: int = 3`, `factory_max_fixes: int = 2`, `factory_max_turns_per_task: int = 6`.
  - `factory.is_factory(services, run_id) -> bool`: True when the `run.factory` event exists for the run.
  - `factory.decide(services, run_id, size: str | None, wm: WorkMode) -> bool`: `off` → False; mode not one-shot project or template domain not code → False; `on` → True; `auto` → size in ("medium", "large"). `ceo_plan` calls it after triage and emits `RUN_FACTORY = "run.factory"` (payload: size) once when True.
  - For a factory run `ceo_plan` builds the plan messages with `mode="tasks"` plus `FACTORY_PLAN_RULES` (below), so the proposal carries `tasks` with `depends_on` and `files`; `check_mode_proposal(proposal, "tasks", "one_shot")` validates it.
  - `_apply_org` for a factory run: adds the proposal tasks with `factory=True` (`tasks_mod.add_proposal_tasks(..., factory=True)`), hires the reviewer seats (Task 7), sends the CEO a short factory brief (no assign instructions: code assigns), and goes to `dispatcher`. `max_attempts` for factory tasks = `1 + factory_max_fixes`.
  - `tools_for_mode` gives factory builders `task_done` and `ask_question` (Task 10); the CEO gets `add_tasks`, `assign_task` (manual override), `answer_question`.

`FACTORY_PLAN_RULES` (exact copy for the prompt):
```
Split the work into 2-12 tasks a single engineer can each finish in one sitting.
Each task: a title, a spec precise enough to test, acceptance criteria, depends_on (ids T1, T2... by position in your list; only real dependencies) and files (the paths or globs it will change).
Tasks that share files must depend on each other. Put shared foundations (project setup, data model) first.
```

- [ ] **Step 1: Write failing tests**: `test_small_run_is_not_factory`, `test_medium_run_is_factory` (factory=auto, size medium), `test_factory_on_forces_fake_runs` (factory=on, fake LLM: proposal tasks reach the board with `factory=True`, CEO gets the factory brief, run goes to dispatcher), `test_versions_run_is_never_factory`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** Extend `FakeLLM`'s scripted CEO proposal (the demo script used when `factory=on`) with 3 tasks: T1 setup (files `["pyproject.toml","src/app/__init__.py"]`), T2 depends T1 (files `["src/app/core.py"]`), T3 depends T1 (files `["src/app/cli.py"]`).
- [ ] **Step 4: Run** `uv run pytest tests/test_factory_graph.py tests/test_llm_router.py tests/test_work_modes_graph.py -q` → PASS.
- [ ] **Step 5: Commit** `"Factory: medium and large runs plan a task graph"`

### Task 3: One worktree and branch per task

**Files:**
- Modify: `src/aicorp/workspace/manager.py`, `src/aicorp/runtime/factory.py`, `src/aicorp/runtime/resume.py`
- Modify call sites to `factory.workspace_for`: `tools/workspace.py`, `tools/shell.py`, `tools/sandbox_tools.py`, `tools/task_tools.py`, `tools/memo_tools.py:111`, `runtime/agent_turn.py:77,144`, `runtime/claude_code_builder.py:125`
- Test: `tests/test_factory_worktrees.py`

**Interfaces:**
- Produces:
  - `Workspace.add_worktree(name: str, branch: str, base: str = "main") -> Workspace`: `git worktree add -B <branch> <root>.tasks/<name> <base>` (path next to the run root, never inside it); returns a `Workspace` for it whose `git_dir` is `<main git_dir>/worktrees/<name>`. If the path already exists and is a registered worktree, returns it unchanged (idempotent).
  - `Workspace.remove_worktree(name: str) -> None` (`git worktree remove --force`, then prune).
  - `Workspace.merge(branch: str, *, author: str, message: str) -> MergeResult` on the main workspace: `git merge --no-ff`; on conflict runs `git merge --abort` and returns the conflicting paths. `MergeResult(sha: str | None, conflicts: list[str])` (pydantic).
  - `Workspace.diff(base: str, head: str, *, max_chars: int = 60_000) -> str` (`git diff base...head`, truncated with a `... (N more chars)` line).
  - `Workspace.merge_into_worktree(branch_from: str) -> list[str]`: in a task worktree, `git merge --no-commit <branch_from>`; leaves conflict markers; returns conflicted paths (empty = clean, then commits).
  - `factory.task_workspace(services, run_id, task_id) -> Workspace` (branch `task/<task_id>`, name `<task_id>`; base = main's current head).
  - `factory.workspace_for(services, run_id, agent_id) -> Workspace`: in a factory run, the worktree of the agent's in-progress task (`assigned` status and `assignee_id == agent_id`); otherwise `services.workspaces.get(run_id)`.
  - The main workspace's branch is `main` (rename the initial branch at `_init` when it is `master`; existing runs: `current_branch()` used as base).

- [ ] **Step 1: Failing tests**: `test_task_workspace_on_own_branch` (write in T1 worktree, commit; main has no file; branch `task/T1` has it), `test_task_workspace_is_idempotent` (call twice and after a fresh `WorkspaceManager` → same root, no error), `test_merge_clean_and_conflict` (two worktrees edit the same line; first merges, second returns `conflicts == ["a.txt"]` and main is clean, no `MERGE_HEAD`), `test_workspace_for_routes_assigned_builder` (assigned builder → worktree root; CEO → main root), `test_write_file_tool_writes_to_task_worktree`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** Use the existing `_git(root, git_dir, ...)` helper and `_commit_lock(main root)` around worktree add/remove and merges. `resume.py`: before resuming a factory run, `git worktree prune` and drop a stale `index.lock` in each worktree git dir.
- [ ] **Step 4: Run** `uv run pytest tests/test_factory_worktrees.py tests/test_workspace.py tests/test_local_workspace.py tests/test_tools.py -q` → PASS.
- [ ] **Step 5: Commit** `"Factory: one git worktree and branch per task"`

### Task 4: Auto-assign, worker pool and collision control

**Files:**
- Modify: `src/aicorp/runtime/factory.py`, `src/aicorp/runtime/dispatcher.py` (`_dispatch_tasks`), `src/aicorp/tools/task_tools.py` (`_assign_task`)
- Test: `tests/test_factory_board.py` (more), `tests/test_factory_graph.py`

**Interfaces:**
- Consumes: `ready_tasks`, `blocked_reason`, `task_workspace`.
- Produces:
  - `factory.auto_assign(services, run_id) -> list[str]` (task ids assigned): while in-progress count < `factory_max_parallel`, give the next ready task to an idle builder (active, role builder/fixer, `task_done` in tools, no in-progress task). Emits `task.assigned` (payload adds `by: "factory"`, `branch`), creates the worktree, sends the task memo (same body as `_assign_task`, plus "You are on branch task/<id> in your own folder; only change this task's files: <files>"). A builder never holds two tasks.
  - `_dispatch_tasks` calls `auto_assign` first when `is_factory`; the run's `tasks_review` end condition is unchanged (board complete and no work).
  - `assign_task` in a factory run is denied with `blocked_reason` when the task is not ready, and with `"the worker pool is full (3 in progress)"` at the limit.
  - When no builder is idle but tasks are ready and the pool has room, HR (large runs) or code (medium) hires one more builder from the template seat, up to `max_agents` (existing cap).

- [ ] **Step 1: Failing tests**: `test_auto_assign_respects_pool_and_deps` (5 independent tasks, 3 builders, pool 3 → 3 assigned; none dependent), `test_auto_assign_skips_file_collision`, `test_manual_assign_denied_when_blocked`, `test_one_task_per_builder`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** the factory tests and `tests/test_work_modes_tasks.py` → PASS.
- [ ] **Step 5: Commit** `"Factory: auto-assign ready tasks within a worker pool; file claims lock tasks"`

### Task 5: Typed handoffs

**Files:**
- Create: `src/aicorp/models/handoffs.py`
- Modify: `src/aicorp/tools/task_tools.py` (`TaskDoneArgs` → `TaskHandoff` fields), `src/aicorp/runtime/claude_code_builder.py` (HANDOFF block + factory `task_done`), `src/aicorp/runtime/factory.py`, `src/aicorp/observability/trace.py`
- Test: `tests/test_factory_handoffs.py`

**Interfaces:**
- Produces (pydantic, all fields bounded: strings ≤ 2000, lists ≤ 30):
  - `TaskHandoff(task_id: str, summary: str, files_changed: list[str] = [], tests_run: list[str] = [], confidence: Literal["low","medium","high"] = "medium", assumptions: list[str] = [], questions: list[str] = [])` — builder → tester.
  - `TestReport(task_id: str, passed: bool, ran: list[str], could_not_run: list[str], failures: list[str], commit: str | None)` — tester → builder/reviewers.
  - `ReviewComment(file: str = "", line: int | None = None, severity: Literal["blocker","minor"], text: str)`; `Review(task_id: str, specialty: Literal["all","security","tests","style","performance"], approved: bool, comments: list[ReviewComment])` — reviewer → builder.
  - `MergeReport(task_id: str, merged: bool, sha: str | None, pr_number: int | None, conflicts: list[str])` — merger → CEO.
  - `SpecGap(task_id: str, question: str, blocking: bool = True)` — builder → CEO (peer-to-peer "the spec is missing X").
  - `factory.handoff(services, run_id, model: BaseModel, *, from_id: str, to_id: str) -> None`: emits `handoff` with `schema = type(model).__name__`, `task_id`, `data = model.model_dump()`.
  - `task_done` takes the `TaskHandoff` fields (old `summary`-only calls still validate); it commits in the agent's task worktree, emits `task.done` (commit, summary) and the `TaskHandoff` handoff.
  - Claude Code builders end a factory task turn with `STATUS: DONE` and a fenced block `HANDOFF {json}` (a `TaskHandoff` without task_id). `parse_handoff(result: str) -> dict | None`. On DONE in a factory run with an assigned task, code calls the `task_done` handler for the builder (a missing or invalid block → summary = last 500 chars of the result, confidence "medium"). Add to `RULES` for factory runs: the HANDOFF format and "list every test command you ran in tests_run".
  - Trace: handoff events appear as `handoff` edges (from → to, label = schema).

- [ ] **Step 1: Failing tests**: `test_task_done_emits_typed_handoff`, `test_claude_code_done_calls_task_done_in_factory` (fake runner returns result with STATUS + HANDOFF; task becomes `testing`, handoff data matches), `test_bad_handoff_block_falls_back`, `test_trace_shows_handoff_edges`.
- [ ] **Step 2–4:** run → FAIL, implement, run `tests/test_factory_handoffs.py tests/test_llm_router.py tests/test_observability_trace.py` → PASS.
- [ ] **Step 5: Commit** `"Factory: typed handoffs between builder, tester, reviewers and merger"`

### Task 6: Real verification per task (test report, package check)

**Files:**
- Create: `src/aicorp/roles/deps_check.py`
- Modify: `src/aicorp/roles/tester.py` (`run_task_test`)
- Test: `tests/test_factory_review.py` (verification part)

**Interfaces:**
- Produces:
  - `deps_check.declared(root: Path) -> dict[str, list[str]]`: `{"pypi": [...], "npm": [...]}` from `requirements*.txt`, `pyproject.toml` (`[project].dependencies`, optional deps), `package.json` (dependencies, devDependencies). Names normalised (PEP 503 for PyPI).
  - `deps_check.missing(names: dict[str, list[str]], *, fetch: Callable[[str], int] | None = None, timeout_s: float = 5.0) -> list[str]`: HEAD/GET `https://pypi.org/pypi/<name>/json` and `https://registry.npmjs.org/<name>`; a 404 → missing (`"pypi:foo-bar"`); network errors → not reported (unknown, recorded in `could_not_run`). At most 40 names per run of the check; results cached per process.
  - `run_task_test` in a factory run: runs `deps_check` on the snapshot; any missing package is a failure `"package does not exist: pypi:foo-bar"`. It emits a `TestReport` handoff (ran = each command and its exit code, could_not_run = skipped checks with the reason) to the builder.
  - Setting `deps_check: bool = True` (env `AICORP_DEPS_CHECK`); tests pass a fake `fetch`.

- [ ] **Step 1: Failing tests**: `test_declared_reads_three_formats`, `test_missing_flags_404_only`, `test_task_test_fails_on_hallucinated_package` (fetch returns 404 for `fastapi-magic`), `test_task_test_emits_test_report`.
- [ ] **Step 2–4:** FAIL → implement → `uv run pytest tests/test_factory_review.py tests/test_work_modes_graph.py -q` PASS.
- [ ] **Step 5: Commit** `"Factory: per-task test report and a check that declared packages exist"`

### Task 7: Specialist reviewers

**Files:**
- Create: `src/aicorp/roles/reviewers.py`
- Modify: `src/aicorp/runtime/graph.py` (node `task_review`), `src/aicorp/runtime/dispatcher.py`, `src/aicorp/roles/ceo.py` (`reviewer_agent_spec`)
- Test: `tests/test_factory_review.py`

**Interfaces:**
- Consumes: `Workspace.diff`, `Review`, `ReviewComment`, `factory.handoff`, `TestReport`.
- Produces:
  - `reviewers.specialties(size: str) -> list[str]`: `"large"` → `["security","tests","style","performance"]`; else `["all"]`.
  - `reviewers.review_task(services, run_id, task_id) -> list[Review]`: per specialty one `governed_call` by the reviewer seat with a `submit_review` tool (`Review` schema without task_id/specialty). Prompt carries the task spec and criteria, the latest `TestReport`, and the diff `main...<task commit>` as an untrusted block (`tester.untrusted_block`). A reply without the tool call counts as approved with no comments, plus a `review.skipped` warning in the payload. Emits one `Review` handoff per review and one `task.reviewed` (approved = all approved; reviews; attempt).
  - Rejected: memo to the builder (the blocker comments, file:line) — the builder fixes on the same branch and calls `task_done` again (re-test, re-review).
  - `ceo.reviewer_agent_spec(run_id, rs, template) -> AgentSpec`: role `reviewer`, protected, outside the CEO subtree (like the tester), model = the tester's model; tools `[]`. `_apply_org` hires one for factory runs.
  - Dispatcher (factory): `Send("task_review", {...})` for every `reviewing` task, alongside `task_test`.
  - Prompts (exact first line per specialty): security "Find security problems: injection, unsafe input handling, secrets in code, unsafe file or shell use."; tests "Check the tests: do they cover the acceptance criteria and edge cases, and would they fail if the code were wrong?"; style "Check readability and consistency with the rest of the codebase; only flag what makes the code harder to change."; performance "Find avoidable slowness: repeated work, N+1 queries, unbounded loops or memory."; all = the four lines together. Each ends: "Mark a comment blocker only if the task should not merge without the fix."

- [ ] **Step 1: Failing tests**: `test_medium_has_one_combined_review`, `test_large_has_four_specialist_reviews`, `test_blocker_rejects_and_memos_builder`, `test_minor_only_approves`, `test_reviewer_sees_diff_as_untrusted`.
- [ ] **Step 2–4:** FAIL → implement (fake LLM scripted `submit_review` replies) → PASS with `tests/test_factory_review.py tests/test_roles.py`.
- [ ] **Step 5: Commit** `"Factory: specialist reviewers judge each task's diff before merge"`

### Task 8: Merge, PR per task, conflict handler

**Files:**
- Modify: `src/aicorp/runtime/factory.py` (`merge_task`), `src/aicorp/runtime/graph.py` (node `task_merge`), `src/aicorp/runtime/dispatcher.py`, `src/aicorp/repos/manager.py` (runtime helpers, no agent gate)
- Test: `tests/test_factory_merge.py`

**Interfaces:**
- Consumes: `Workspace.merge`, `merge_into_worktree`, `RepoManager` (`create_branch`, `push`, `open_pr`, `merge_pr(expected_sha=)`), `MergeReport`.
- Produces:
  - `factory.merge_task(services, run_id, task_id) -> MergeReport`: kill switch engaged → raise `Halted`. Refuse (as a conflict) if any file in the task commit contains `<<<<<<< ` / `>>>>>>> ` lines. Merge `task/<id>` into main with author `merger`. Clean → when `services.repos.connected_mode()` and the run has a project repo: push the branch, open a PR (title `"<id>: <title>"`, body = TaskHandoff summary + TestReport + reviews as markdown), merge it with `expected_sha`, then push main; GitHub errors are recorded in the MergeReport payload and do not undo the local merge. Emits `task.merged`, the `MergeReport` handoff to the CEO, removes the worktree.
  - Conflict → `merge_into_worktree("main")` in the task worktree (markers left), pick the fixer (an active `fixer` seat, else the task's builder), emit `task.conflict`, memo the fixer: "Merge conflict with main in: <files>. Resolve the conflict markers, keep both tasks' behaviour, run the tests, then call task_done." Next `task_done` → re-test → re-review → merge.
  - Dispatcher (factory): `Send("task_merge", ...)` for every `merging` task, one at a time per run (merges are serialised: at most one `task_merge` per superstep).
  - Merge approval: setting `factory_merge_approval: bool = False` (env `AICORP_FACTORY_MERGE_APPROVAL`). When True, a `merging` task waits for the owner: `merge_task` emits `human.interrupt` (kind `merge`, task_id, the MergeReport preview) once, and merges only after `POST /api/runs/{id}/tasks/{task_id}/merge` with `{"approve": true}`; `{"approve": false, "note": "..."}` sends the task back to its builder with the note (counts as a rejected review). The Factory panel shows Approve / Send back buttons on such cards.
- Note: `merge_pr`'s `expected_sha` is the pushed branch head.

- [ ] **Step 1: Failing tests**: `test_clean_merge_marks_passed_and_removes_worktree`, `test_merge_conflict_goes_to_fixer`, `test_conflict_markers_never_merge`, `test_pr_opened_and_merged_when_connected` (fake `RepoBackend`), `test_github_error_keeps_local_merge`, `test_no_merge_after_killswitch`, `test_merge_waits_for_owner_when_approval_on`, `test_owner_send_back_returns_task_to_builder`.
- [ ] **Step 2–4:** FAIL → implement → PASS with `tests/test_factory_merge.py tests/test_repo_v7.py tests/test_repo_v7_github.py`.
- [ ] **Step 5: Commit** `"Factory: merge each reviewed task; PR per task on GitHub; conflicts go to a fixer"`

### Task 9: Loop limits, repeat detector, escalation

**Files:**
- Modify: `src/aicorp/runtime/factory.py`, `src/aicorp/runtime/dispatcher.py`, `src/aicorp/runtime/agent_turn.py` (turn count per task)
- Test: `tests/test_factory_loops.py`

**Interfaces:**
- Produces:
  - `factory.fingerprint(failures: list[str]) -> str`: sha1 of the failures with numbers, hex ids and paths' line numbers stripped, sorted, first 12 hex chars.
  - `factory.check_loops(services, run_id) -> list[str]` (called each factory superstep, returns task ids escalated): for each in-progress task, (a) the same fingerprint on two consecutive failed verdicts or rejected reviews, or (b) more than `factory_max_turns_per_task` builder turns on the task → escalate one level up, once per level: level 1 `ceo` (memo to the CEO with task, failures and the builder's last handoff; the CEO may `assign_task` it to another builder, `add_tasks` to split it, or answer); level 2 `owner` (a `human.interrupt` with kind `escalation` and a memo to the owner; the run keeps working on other tasks). Emits `task.escalated`.
  - Escalation level 2 fires only if the problem repeats after level 1 (a new failing verdict with the same fingerprint, or another `factory_max_turns_per_task` turns).
  - Builder turns per task are counted from `llm.call`/`builder.session` events of the assignee after the task's latest `task.assigned`.
  - Explicit stop conditions written into every factory builder's task memo: "Stop and hand off when: your tests pass (task_done), you are blocked (ask_question), or you have tried the same fix twice."

- [ ] **Step 1: Failing tests**: `test_fingerprint_ignores_line_numbers`, `test_same_failure_twice_escalates_to_ceo`, `test_escalation_fires_once_per_level`, `test_repeat_after_ceo_escalates_to_owner`, `test_turn_cap_escalates`.
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5: Commit** `"Factory: repeat detector and escalation from builder to CEO to owner"`

### Task 10: Clarification and uncertainty

**Files:**
- Modify: `src/aicorp/tools/task_tools.py` (`ask_question`, `answer_question`), `src/aicorp/runtime/claude_code_builder.py` (`STATUS: BLOCKED` with `QUESTION:`), `src/aicorp/runtime/factory.py`, `src/aicorp/tools/registry.py`
- Test: `tests/test_factory_handoffs.py` (more)

**Interfaces:**
- Produces:
  - Tool `ask_question(task_id: str, question: str, blocking: bool = True)` for builders/fixers: emits a `SpecGap` handoff to the CEO and a `kind="question"` memo. Blocking questions pause auto-assign of nothing (the builder just waits; its turn ends).
  - Tool `answer_question(task_id: str, answer: str, update_spec: bool = False)` for the CEO: memo to the asker; `update_spec=True` appends the answer to the task spec via a `task.spec_updated` event (`TASK_SPEC_UPDATED = "task.spec_updated"`: task_id, text) that the board folds into `Task.spec`.
  - The CEO's factory brief says: answer from the goal and brief; if only the owner can answer, use the existing owner-question path (`ask_owner` / `human.interrupt`).
  - Claude Code: a result with `STATUS: BLOCKED` and a line `QUESTION: ...` in a factory task → code calls `ask_question` for the builder.
  - A `TaskHandoff` with `confidence == "low"` or non-empty `questions`: the CEO gets a memo with the assumptions and questions at the same time as the tester starts (the test is not delayed).
  - `RULES` (Claude Code) gains, for all runs: "Before you use a library, confirm it exists and has the API you need (`pip index versions <name>`, `npm view <name> version`, or read its installed source). Never invent package names or functions."

- [ ] **Step 1: Failing tests**: `test_ask_question_reaches_ceo_as_spec_gap`, `test_answer_with_update_spec_changes_task_spec`, `test_claude_code_blocked_question`, `test_low_confidence_handoff_memos_ceo`.
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5: Commit** `"Factory: builders ask the planner; low-confidence handoffs reach the CEO"`

### Task 11: Learning loop (failure tags, lessons for builders)

**Files:**
- Modify: `src/aicorp/runtime/factory.py` (`failure_tags`), `src/aicorp/roles/handbook.py`, `src/aicorp/runtime/claude_code_builder.py` (`build_prompt`), `src/aicorp/runtime/graph.py` (`finish`)
- Test: `tests/test_factory_loops.py` (more), `tests/test_handbook.py`

**Interfaces:**
- Produces:
  - `FAILURE_TAGS = ("spec_ignored", "wrong_assumption", "stuck_loop", "weak_test", "merge_conflict", "missing_package", "build_broken", "review_rejected")`.
  - `factory.failure_tags(services, run_id, task_id) -> list[str]` from code signals only: escalation with fingerprint → `stuck_loop`; a `package does not exist` failure → `missing_package`; a `task.conflict` → `merge_conflict`; rejected review → `review_rejected`; a hidden-test failure while visible tests passed → `weak_test`; build/lint failure → `build_broken`; acceptance-criterion failure in the LLM review → `spec_ignored`; a SpecGap answered with `update_spec` → `wrong_assumption`. Emitted as `task.failed`/`task.merged` payload field `tags`, and summed into the `run.ended`-time lessons prompt.
  - `handbook.write_lessons` receives the run's tag counts and the reviewers' blocker comments (≤ 20) as code-made facts; lessons get `tags`.
  - `handbook.lessons_for(services, goal, template, *, audience: Literal["ceo","builder"] = "ceo")`; `build_prompt` (first turn) adds up to 5 builder lessons as an untrusted "Lessons from past projects" block.

- [ ] **Step 1: Failing tests**: `test_failure_tags_from_signals` (one test per tag source), `test_builder_prompt_has_lessons`, `test_lessons_prompt_gets_tag_counts`.
- [ ] **Step 2–4:** FAIL → implement → PASS with `tests/test_handbook.py`.
- [ ] **Step 5: Commit** `"Factory: failure tags on every failed task; lessons reach builders"`

### Task 12: Factory panel and API

**Files:**
- Create: `src/aicorp/ui/factory.js`, `tests/ui/factory.test.mjs`
- Modify: `src/aicorp/api/app.py`, `src/aicorp/ui/app.js`, `src/aicorp/ui/index.html`, `src/aicorp/ui/styles.css`, `src/aicorp/ui/office.js` (`EVENT_TYPES` += the Task 1/2/10 events), `src/aicorp/ui/state.js` (board mirror: new statuses)
- Test: `tests/test_factory_graph.py` (API part)

**Interfaces:**
- Produces:
  - `GET /api/runs/{run_id}/factory` → `{"factory": bool, "pool": {"max": 3, "busy": n}, "tasks": [{id, title, status, depends_on, files, assignee_name, attempts, branch, blocked: str|null, reviews: [{specialty, approved, blockers}], merged_sha, pr_number, escalations, tags, cost_usd}], "totals": {todo, in_progress, passed, failed, retries, reviews_rejected, escalations, cost_usd}}`. `cost_usd` per task = llm.call cost of the assignee(s) between the task's assignment and its end.
  - `factory.js`: `renderFactory(el, data)` — columns Todo / Building / Testing / Review / Merging / Done / Failed; each card: id, title, assignee, attempts `n/3`, blocked reason, review chips (✔/✖ per specialty), PR link, cost; header line with pool `busy/max`, retries, escalations, total cost. Pure functions `columns(tasks)` and `cardText(task)` for tests.
  - The rail's Tasks panel shows the Factory view when `factory` is true (same button, same shortcut T).
- Replay: a finished run's panel renders from the same API (event-derived), so "replay of a full project run" uses the existing replay scrubber.

- [ ] **Step 1: Failing tests**: `columns()` groups by status, `cardText()` shows `blocked` and `2/3`; API test returns the shape above for a fake factory run.
- [ ] **Step 2–4:** FAIL → implement → `node --test tests/ui/factory.test.mjs` and `uv run pytest tests/test_factory_graph.py tests/test_ui_static.py -q` PASS.
- [ ] **Step 5: Commit** `"Factory: panel and API (queue, workers, retries, reviews, cost)"`

### Task 13: End-to-end demo, docs, full suite

**Files:**
- Create: `docs/software-factory.md`, `tests/e2e/test_factory_e2e.py`
- Modify: `README.md`, `CHANGELOG.md`, `docs/decisions.md`
- Test: the whole suite.

- [ ] **Step 1: Write the e2e test**: `AICORP_FACTORY=on`, fake LLM, 3-task demo: T1 merges first; T2 and T3 run in parallel after it; T3's first review rejects (blocker) and passes after a fix; T2's merge conflicts once and the fixer resolves it; the run finishes `finished` with 3 `task.merged`, a verified report, and handoff events of every schema.
- [ ] **Step 2:** make it pass (fix what it finds).
- [ ] **Step 3: Docs**: `docs/software-factory.md` — the flow, settings, events, and a spec-vs-built table for all 15 areas of the upload (built / already existed / not built: Codex workers by the owner's choice; Redis/Postgres/cloud → cloud-stack plan).
- [ ] **Step 4: Run** `uv run pytest -q -p no:cacheprovider` (background, ~15 min) and `node --test tests/ui/*.test.mjs` → all pass.
- [ ] **Step 5: Check in Chrome** on `aicorp serve --fake` with `AICORP_FACTORY=on`: the Factory panel moves cards through the columns.
- [ ] **Step 6: Commit** `"Software factory: end-to-end demo, docs"`
