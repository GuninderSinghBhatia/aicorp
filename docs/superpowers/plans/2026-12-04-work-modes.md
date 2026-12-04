# Work modes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Prompt-bar modes "Build a project" (one shot / in versions with an owner go-ahead
between versions) and "Complete tasks" (task board, per-task testing in parallel), plus
agent-only meetings with readable notes.

**Architecture:** Everything stays inside the fixed LangGraph (`runtime/graph.py`): two new
interrupt nodes (`version_review`, `tasks_review`) and two new fan-out nodes (`task_prepare`,
`task_test`). Mode, stages and the task board are event-sourced (new event types, pure
derivation functions); no new DB columns.

**Tech Stack:** Python 3.12, LangGraph, pydantic, FastAPI, pytest; vanilla JS UI + node tests.

**Spec:** `docs/superpowers/specs/2026-12-04-work-modes-design.md`

## Global Constraints

- One-shot project runs behave as today except meetings (no owner seat).
- All new fields on frozen models are optional with defaults; old runs load unchanged.
- Every graph node is idempotent on resume (re-runs from the top).
- Works in `--fake` mode. Fake scripts for the new modes are reactive (callables that read
  their prompt), because a fresh process rebuilds the FakeLLM for each owner action.
- Deviation from the spec (builder's call, allowed by "left to the builder"): mode/style are
  stored in a `run.mode` event emitted right after `run.started`, not in new `runs` columns,
  so neither store schema changes.

## Review Focus

1. Owner clicks "Build version 2" twice (double submit) → second call 409, one stage.started.
2. Server restarts while parked at `version_review` / `tasks_review` → the dialog is back and
   answering it continues the run (resume from checkpoint).
3. Kill while parked at a review → run halted, no further work.
4. A builder calls `task_done` for a task not assigned to it, or unknown id → tool denied.
5. Owner adds tasks while all builders are idle and the board is complete → the run does not
   end as stalled; the CEO gets the memo and the run continues.

---

### Task 1: Mode, proposal fields, events

**Files:**
- Create: `src/aicorp/runtime/modes.py`
- Modify: `src/aicorp/models/org.py` (OrgProposal), `src/aicorp/models/events.py`,
  `src/aicorp/runtime/company.py` (`start(..., mode, style)`), `src/aicorp/roles/ceo.py`
  (`build_plan_messages(goal, template, mode="project", style="one_shot")`, `parse_proposal`
  checks)
- Test: `tests/test_work_modes.py`

**Interfaces (produces):**
- `VersionPlan(name: str, goal: str, spec: str, acceptance_criteria: list[str])`,
  `TaskPlan(title: str, spec: str, acceptance_criteria: list[str])` in `models/org.py`;
  `OrgProposal.versions: list[VersionPlan] = []`, `OrgProposal.tasks: list[TaskPlan] = []`.
- Events: `RUN_MODE="run.mode"`, `STAGE_STARTED="stage.started"`, `STAGE_PASSED="stage.passed"`,
  `TASK_ADDED`, `TASK_ASSIGNED`, `TASK_DONE`, `TASK_VERDICT`, `TASK_FAILED` (`task.*`).
- `modes.WorkMode(mode: Literal["project","tasks"], style: Literal["one_shot","versions"])`;
  `work_mode(services, run_id) -> WorkMode` (default project/one_shot);
  `current_stage(services, run_id) -> int` (0-based index of latest stage.started, 0 if none);
  `stage_proposal(services, run_id) -> OrgProposal` (versions: current version spec, criteria
  = all versions up to current; else approved proposal unchanged).
- `ceo.check_mode_proposal(proposal, mode, style)` raises ValueError: versions needs 2..4,
  tasks needs ≥1 task.

- [ ] Tests: `test_work_mode_default`, `test_work_mode_from_event`,
  `test_stage_proposal_accumulates_criteria` (v2 criteria = v1+v2, spec = v2's),
  `test_check_mode_proposal_versions_bounds` (1 and 5 rejected, 2 ok),
  `test_plan_prompt_mentions_versions/tasks`.
- [ ] Implement; tests pass; commit.

### Task 2: Agent-only meetings with notes

**Files:** Modify `src/aicorp/meetings/meeting.py`, `src/aicorp/runtime/graph.py`
(`meeting_node`), `src/aicorp/config.py` (`meeting_max_rounds = 1`),
`src/aicorp/demo/meeting_voices.py`; tests `tests/test_meetings*.py` updated.

**Interfaces (produces):**
- `meeting_node` never calls `interrupt()`; runs all rounds then `close_meeting`.
- `write_meeting_notes` private tool `{decided, who, cut, risks: list[str] (≤4 each)}`;
  `meeting.decision` payload gains `notes: dict[str, list[str]]`; `decision` text =
  `render_notes(notes)`: lines `Decided: a; b` etc., empty sections omitted.
- `due_trigger` per mode: one shot unchanged; versions → `kickoff_v<N>` once per stage
  (agenda "Kickoff: <version name>") and `before_delivery` only on the last stage; tasks →
  `after_planning` only.
- Speaker prompt: "Speak once: 1-2 sentences"; `_SPEECH_LIMIT = 400`.

- [ ] Tests: `test_meeting_never_interrupts` (full demo run, no human.interrupt kind meeting,
  run finishes with only org approval), `test_notes_from_tool_call`,
  `test_notes_fallback_plain_text`, `test_render_notes_skips_empty`.
- [ ] Update existing meeting tests that answered the seat; full meeting tests pass; commit.

### Task 3: Versions flow

**Files:** Modify `runtime/graph.py` (apply_org brief, tester_branch, new `version_review`
node), `roles/tester.py` (use `stage_proposal`; per-stage prepare dirs; run all stages'
suites), `runtime/company.py` (`respond` handles `version_review`); create
`src/aicorp/demo/versions_script.py`; test `tests/test_work_modes_graph.py`.

**Interfaces:**
- interrupt payload `{"kind":"version_review","index":i,"name","next_name","total","summary",
  "passed": true}`; answer `{"continue": bool, "note": str}`.
- continue → `store.clear_done`, `store.reset_tester_attempts(run_id)` (new store method in
  both stores: sets tester_attempts=0), emit `stage.started{index:i+1,name}`, memo CEO
  subject `"Build version {i+2}: {name}"`, goto `tester_prepare`.
- stop → `end_run(..., "finished", f"stopped_after_version_{i+1}")`.
- test.prepared payload `stage: int`; visible dir `acceptance_tests/v{N}/`, hidden
  `hidden/v{N}/` (N = index+1); one-shot keeps today's paths.
- `build_versions_demo_llm(skip_planning=False)`: two versions of the todo app (v1 add/list,
  v2 + done), reactive callables.

- [ ] Tests: `test_versions_pauses_after_v1`, `test_versions_continue_then_finish`
  (2 test.prepared with stage 0/1, run finished), `test_versions_stop_after_v1`,
  `test_versions_review_survives_new_company` (new Company instance answers it),
  `test_versions_kill_at_review`.
- [ ] Implement; tests pass; commit.

### Task 4: Task board and tools

**Files:** Create `src/aicorp/runtime/tasks.py`, `src/aicorp/tools/task_tools.py`; modify
`tools/base.py` (TOOL_NAMES, ROLE_TOOLS untouched; `MODE_TOOLS={"tasks":{"ceo":[...],
"builder":["task_done"],"fixer":["task_done"]}}`), `tools/registry.py`/services wiring,
`roles/org_tools` CEO `declare_done` removed in tasks mode (company.start + apply_org adjust
tools).

**Interfaces:**
- `Task(id, title, spec, acceptance_criteria, status, assignee_id, attempts, commit,
  failures)`; statuses `todo|assigned|testing|passed|failed`.
- `task_board(events: list[Event], max_attempts: int) -> list[Task]` (pure).
- `board(services, run_id) -> list[Task]`.
- Tools: `assign_task(task_id, agent, note="")`, `add_tasks(tasks: list[TaskPlan])`,
  `task_done(task_id, summary)`. `task_done` commits the workspace under a per-run lock and
  records the commit hash.

- [ ] Tests: `test_board_lifecycle` (added→assigned→testing→passed),
  `test_board_fail_then_retry_then_failed` (max_attempts), `test_task_done_wrong_assignee_denied`,
  `test_task_done_unknown_id_denied`, `test_assign_task_sends_memo`.
- [ ] Implement; tests pass; commit.

### Task 5: Tasks flow in the graph

**Files:** Modify `runtime/dispatcher.py` (tasks mode fan-out), `runtime/graph.py`
(`task_prepare`, `task_test`, `tasks_review`), `roles/tester.py`
(`prepare_task_tests(services, run_id, task_id)`, `run_task_test(services, run_id, task_id)
-> Verdict` testing a snapshot of the task commit via `git archive` into a temp dir);
create `src/aicorp/demo/tasks_script.py`; tests in `tests/test_work_modes_graph.py`.

**Interfaces:**
- Send payload `{"run_id","task_id","superstep"}` to `task_prepare` / `task_test`; both edge
  into `hr_check`.
- Dispatcher tasks mode: if board complete (all passed/failed, ≥1 task) and no ready agent →
  goto `tasks_review`. Unprepared tasks → `task_prepare` sends; `testing` tasks without a
  verdict for their commit → `task_test` sends; plus ready agents.
- interrupt `{"kind":"tasks_review","passed":n,"failed":m,"tasks":[{id,title,status}]}`;
  answer `{"add": text}` → memo CEO "New tasks from the owner"; `{"finish": true}` → finished
  if any passed else failed `no_task_passed`.
- Failed verdict → memo to the assignee (copy CEO) with failures.

- [ ] Tests: `test_tasks_all_pass_then_review`, `test_tasks_failure_goes_back_and_passes`,
  `test_tasks_add_more_at_review`, `test_tasks_finish`, `test_add_tasks_while_idle_not_stalled`.
- [ ] Implement; tests pass; commit.

### Task 6: API, CLI and fake demos

**Files:** `api/schemas.py` (StartRunRequest/RunSummary `mode`, `style`; `ReviewRequest`,
`TasksRequest`), `api/app.py` (`POST /review`, `POST /tasks`, `GET /tasks`), `api/runner.py`
(`start` passes mode/style; `review`, `add_tasks`; `message` in tasks mode = add tasks),
`cli.py` (`run --mode --versions`, `review` command; `services_for(..., mode, style)` picks
demo LLM in fake mode); `ActionAccepted.action` adds `"review","tasks"`.

- [ ] Tests (`tests/test_work_modes_api.py`): start versions run in fake mode → pending
  version_review after approve; `POST /review` twice → second 409; tasks start → `GET /tasks`
  lists board; `POST /tasks` on non-tasks run → 409.
- [ ] Implement; tests pass; commit.

### Task 7: UI

**Files:** `ui/index.html`, `ui/app.js`, `ui/state.js`, `ui/api.js`, `ui/prefs.js`,
`ui/styles.css`; tests `tests/ui/modes.test.mjs`.

- Prompt bar: segmented "Build a project | Complete tasks"; "One shot | In versions";
  remembered in prefs (`workMode`, `workStyle`); tasks placeholder "One task per line"; msg
  mode label "Add tasks" in tasks runs.
- state.js: `run.mode` → `s.mode/s.style`; `stage.*` → `s.stage`; `task.*` → `s.tasks` board
  (same derivation as Python); `meeting.decision.notes` kept.
- Approval dialog lists roadmap / tasks. Version-ready and tasks-review dialogs (as spec §6).
  Lounge: notes card, no "Take your turn". Tasks panel shows the task board in tasks runs.
  Runs list shows mode label.
- [ ] Tests: state reducer for run.mode/stage/task events; notes rendering helper;
  prompt-bar request body. Run `node --test tests/ui`. Commit.

### Task 8: Docs and full suite

- [ ] Update `docs/GUIDE.md` (how to use the modes), CHANGELOG if present.
- [ ] Full pytest in background; node UI tests; fix regressions; commit.
- [ ] Live check: `uv run aicorp serve --fake`, start each mode in the browser.
