# Work modes: build a project (one shot or in versions) and complete tasks

Date: 2026-12-04. Branch `work-modes` (worktree `d:\aicorp-wt\modes`, from `github-backup` 88314b3).

## Intent

The owner wants two ways to put the company to work, chosen in the prompt bar before starting:

1. **Build a project with the agent army.** The CEO builds the team, the owner approves, the
   team builds, the tester tests (today's flow). Inside this mode the owner picks:
   - **One shot**: the advanced project in one go (exactly today's behaviour).
   - **In versions**: the CEO plans a roadmap from basic to advanced. Each version is built and
     tested, then shown to the owner. The team **waits for the owner's go-ahead** before
     building the next version.
2. **Complete tasks.** The owner gives many tasks at once (and can add more while the run
   works). The CEO keeps handing tasks to builders; each task goes to testing as soon as its
   builder says it is done, while the other builders keep working. The point: get a lot of
   separate work done at the same time.

Also asked in the same conversation: **meetings are for the agents only**. They run on their
own, never wait for the owner, stay short, and their notes must be easy to read.

## Goals

- A mode choice (project / tasks) and, for projects, a style choice (one shot / versions) when
  starting a run from the prompt bar.
- Versions: a roadmap approved once with the org; one checkpoint after each passing version;
  same team, same workspace, each version builds on the last.
- Tasks: a live task board; per-task assignment, per-task testing in parallel with building;
  tasks can be added while the run works and when all are finished.
- Meetings: no owner seat, one short round, notes in a fixed readable shape.

## Non-goals

- No change to one-shot project runs beyond the meeting change.
- No new CLI commands beyond the flags listed under "API and CLI".
- No per-version GitHub releases or tags (the backup still pushes the workspace as today).
- No reordering or editing of tasks by the owner after they are added (they can message the
  CEO instead).

## Anti-goals (would be a failure even if it "works")

- A run that stops to wait for the owner in a meeting.
- Versions mode that re-hires the team or makes the owner re-approve the org every version.
- Tasks mode where one slow or failing task blocks the others from being tested or delivered.
- Tests written by the team or seen in advance by the team being the only check (the
  independent tester and hidden tests stay, per version and per task).

## Constraints (from the code as it is)

- The graph is fixed (`runtime/graph.py`); agents are rows. Everything new must be nodes and
  routing inside that graph, with LangGraph `interrupt()` for owner checkpoints and `Send` for
  parallel work, and must survive a resume from checkpoint (nodes re-run from the top on
  resume, so every step must be idempotent, like `human_gate` and `meeting_node` today).
- The event log is the source of truth for what happened; new state is event-sourced where
  possible (task board, stages) rather than new tables.
- `Run`, `OrgProposal`, `RunReport` and API schemas are marked FROZEN: only add optional fields
  with defaults, so old runs and old clients keep working. Both `bus/store.py` (SQLite) and
  `bus/store_pg.py` (Postgres) need the same additions.
- Must work with `--fake` (scripted fake LLM, `runtime/fake_llm.py`, `demo/`) so it is testable
  and demoable without spending plan usage.
- Owner's plan seats allow one model call at a time; parallel `Send` turns are already
  serialised by that client, so "in parallel" is logical concurrency, not faster calls.
- UI is one page (`src/aicorp/ui/`), isometric office only; no 2D switch.

## Approaches considered

- **A. One run with checkpoints (chosen by the owner).** Versions and task batches are stages
  inside one run. After a passing version (or when all tasks are finished) the run pauses on an
  owner checkpoint; on "go" the same team and workspace continue. Biggest engine change (stages,
  per-stage tester), but one office, one history, and each version builds on the last.
- **B. A chain of runs.** Each version or batch is a new run seeded from the previous files.
  Little engine change, but a new team and a new approval every time and the office resets;
  works against "keep showing me versions".

The owner picked A.

## Design

### 1. Run settings

- `Run` gains `mode: "project" | "tasks"` (default `"project"`) and `style: "one_shot" |
  "versions"` (default `"one_shot"`; ignored for tasks). New columns in both stores with those
  defaults (schema migration like earlier V-additions). `run.started` payload carries both.
- `StartRunRequest` gains `mode` and `style` with the same defaults. `RunSummary` gains both.

### 2. Planning (CEO)

- `propose_org` gets optional fields, filled according to mode/style (the planning prompt in
  `roles/ceo.py::build_plan_messages` says which to fill):
  - versions: `versions: [{name, goal, spec, acceptance_criteria}]`, 2 to 4 entries, first one
    the basic version, last one the full advanced project. `spec` / `acceptance_criteria` at the
    top level are the whole project's (as today).
  - tasks: `tasks: [{title, spec, acceptance_criteria}]`, one per task the owner gave (the CEO
    may split a vague task in two; it never drops one). Team sized for parallel work.
- `OrgProposal` gets `versions: list[VersionPlan] = []` and `tasks: list[TaskPlan] = []`.
  `parse_proposal` rejects versions-mode proposals with fewer than 2 versions and tasks-mode
  proposals with no tasks (the existing one-retry path handles it).
- The approval dialog shows the roadmap (versions) or the task list (tasks) under the team.
  Approval is given once per run.

### 3. Stages (versions mode)

- A **stage** is one version. The current stage is derived from events: `stage.started`
  (payload `{index, name}`) and `stage.passed` (payload `{index, verdict_event_id}`).
- `roles/tester.py` stops reading `run.approved_proposal` directly; it reads
  `current_test_spec(services, run_id)`, which returns an `OrgProposal`-shaped view:
  one shot / tasks → unchanged proposal; versions → spec of the current version, acceptance
  criteria = this version's plus every earlier version's (earlier versions must keep working).
- `tester_prepare` becomes per stage: idempotent per `(run, stage)` (test.prepared payload gets
  `stage`), visible tests go to `acceptance_tests/v<N>/`, hidden ones to
  `<tester_dir>/<run_id>/hidden/v<N>/`. `run_tester` runs all prepared stages' suites (earlier
  versions' tests are regression tests).
- `apply_org` sends the CEO the version-1 brief (not the whole project) plus the roadmap for
  context, and emits `stage.started` for v1.
- `tester_branch` on PASS in versions mode, when more versions remain: emit `stage.passed`, go
  to a new node `version_review`. On the last version: finish as today.
- `version_review` (new node, like `human_gate`): emits `human.interrupt` once with kind
  `version_review` `{index, name, next_name, summary, verdict}` and calls `interrupt()`. Answer
  `{"continue": true, "note": "..."}` → clear done, reset `tester_attempts`, emit
  `stage.started` for the next version, send the CEO a memo with the next version's brief and
  the owner's note, go to `tester_prepare`. Answer `{"continue": false}` → end the run as
  `finished` (reason `stopped_after_version_<N>`), finish as usual. Kill while waiting → halted.
- `tester_attempts` limit applies per version.

### 4. Task board (tasks mode)

- Task state is event-sourced. New event types:
  `task.added {task_id, title, spec, acceptance_criteria, added_by}`,
  `task.assigned {task_id, agent_id}`, `task.done {task_id, agent_id, summary, commit}`,
  `task.verdict {task_id, passed, failures, attempt, commit}`, `task.failed {task_id, reason}`.
  A pure function `task_board(events) -> list[Task]` derives each task's status:
  `todo → assigned → testing → passed`, or back to `assigned` on a failed verdict, or `failed`
  after `max_tester_retries` failed attempts.
- `apply_org` emits `task.added` for each proposal task and sends the CEO a memo listing them.
- New agent tools (role-gated like existing tools):
  - CEO: `assign_task(task_id, agent_name, note)` → `task.assigned` + a task memo to that agent
    with the task's spec and criteria. `add_tasks([{title, spec, acceptance_criteria}])` →
    `task.added` (used when the owner adds tasks).
  - Builders: `task_done(task_id, summary)` → commits the workspace, emits `task.done` with
    the commit hash. Only the assignee can call it.
- In tasks mode `declare_done` is not offered to the CEO; the run's "done" is derived from the
  board.
- **Per-task testing in parallel.** The dispatcher, in tasks mode, fans out in one superstep:
  `agent_turn` for every ready agent **and** `task_test` for every task in `testing`, plus
  `task_prepare` for every newly added task without prepared tests. New nodes:
  - `task_prepare(task_id)`: the tester writes acceptance tests for that task from its spec
    only (same rules as `prepare_tests`: visible under `acceptance_tests/tasks/<task_id>/`,
    hidden under `<tester_dir>/<run_id>/hidden/tasks/<task_id>/`).
  - `task_test(task_id)`: runs against a **snapshot of the commit** recorded in `task.done`
    (exported to a temp dir), not the live tree, so builders writing meanwhile do not break it.
    Checks: build, team tests, this task's visible and hidden acceptance tests, then the LLM
    review against this task's criteria. Emits `task.verdict`. Fail → memo to the assignee
    (copy to the CEO) with the failures; the task goes back to `assigned`.
- When no agent has work and every task is `passed` or `failed`: go to `tasks_review` (new
  node, like `version_review`): interrupt kind `tasks_review` `{passed, failed, tasks}`.
  Answer `{"add": "text"}` → memo to the CEO "New tasks from the owner" with the text (the CEO
  calls `add_tasks` and assigns them); back to the dispatcher. Answer `{"finish": true}` → end
  the run `finished` if at least one task passed, else `failed` (`no_task_passed`).
- Owner adds tasks **while the run works**: in tasks mode the prompt bar's message mode
  becomes "Add tasks" and posts to `POST /api/runs/{id}/tasks {text}`, which sends the same
  memo to the CEO.
- The stall nudge still applies; the superstep limit still applies (tasks runs can be long:
  the limit check stays as today, raise `max_supersteps` in settings if needed).

### 5. Meetings: agents only, short, readable

- `meeting_node` no longer calls `human_seat_prompt` / `interrupt()`. It runs the round(s) and
  closes the meeting in one execution. `meeting_max_rounds` default becomes 1.
- Speakers: "Speak once: 1-2 sentences" (was 2-4). Speech limit 400 chars.
- The CEO closes with a private tool `write_meeting_notes {decided: [str], who: [str], cut:
  [str], risks: [str]}` (each list at most 4 short items; empty lists allowed). The
  `meeting.decision` payload keeps `decision` (a plain-text rendering of the notes, so old
  readers and the decision memo still work) and adds `notes`. If the tool call is missing or
  invalid, `notes` is built as `{decided: [<the text>]}`.
- Triggers by mode: one shot as today (after planning, first build, before delivery);
  versions → a kickoff at the start of each version and a before-delivery meeting on the last
  version only; tasks → kickoff only.
- The `say` endpoint and `record_human` stay for runs already parked at a meeting seat from
  before this change; new runs never reach them.
- UI: the lounge's "Take your turn" button goes; "Open transcript" opens a **notes card**
  (title, then Decided / Who / Cut / Risks as short bullet lists) with "Show full transcript"
  below.

### 6. UI

- Prompt bar, "new" mode: a segmented choice **Build a project | Complete tasks**. With
  project selected, a second choice **One shot | In versions**. Tasks placeholder: "One task per
  line". Choices are remembered in `prefs.js`.
- Approval dialog: roadmap list (versions) or task list (tasks) under the team.
- **Version ready** dialog (on `version_review`): "Version 1 of 3 (Basic) is ready", what was
  built (CEO's done summary), the test result line, the files link (Files / workspace path),
  an optional "Feedback for the next version" box, buttons **Build version 2** and
  **Stop here**. The top bar's pending chip reads "Version ready".
- **Tasks**: the existing Tasks rail panel (kanban) shows the task board from `task.*` events
  in tasks-mode runs (columns To do / Building / Testing / Done / Failed). The **tasks review**
  dialog: "8 done, 1 failed", a box to add more tasks, buttons **Add tasks** and **Finish**.
- Runs list shows mode and style ("Project · versions", "Tasks").

### 7. API and CLI

- `POST /api/runs` accepts `mode`, `style`.
- `POST /api/runs/{id}/review` `{continue|finish|add, note}` answers `version_review` /
  `tasks_review` (409 when the run is not waiting on one). Handled by the controller like
  `approve`, via `Company.respond`.
- `POST /api/runs/{id}/tasks {text}` adds tasks to a working tasks-mode run.
- `GET /api/runs/{id}/tasks` returns the derived board.
- CLI: `aicorp run --mode tasks|project --versions`; `aicorp review <run> --continue|--stop
  [--note]`. No other CLI work.

### 8. Fake mode and tests

- Fake scripts (`runtime/fake_llm.py`, `demo/`) get a versions script (2 versions, a small
  todo app basic then with due dates) and a tasks script (3 small independent functions, one
  of which fails its first test then passes), so `serve --fake` can demo both modes.
- Tests: proposal parsing per mode; `task_board` derivation (pure); graph runs end to end in
  fake mode for versions (continue, then stop-after-v1) and tasks (parallel test fan-out,
  failure goes back to the builder, add tasks at review, finish); meetings never emit a
  `human.interrupt`; resume from checkpoint while parked at `version_review` and
  `tasks_review`; UI tests (node test runner, like `tests/ui/*.test.mjs`) for the prompt bar
  choices, notes card, task board and review dialogs. One-shot runs: existing suite must stay
  green.

## Calls I made (the owner did not decide these)

- Earlier versions' acceptance tests keep running in later versions (regressions fail).
- "Stop here" after a version ends the run as **finished**, not failed.
- Tasks are tested against a snapshot of the builder's commit.
- A task that fails `max_tester_retries` times is marked failed and the run goes on.
- Tasks-mode run ends `finished` if at least one task passed.
- Meetings: one round, 1–2 sentences each, notes in four headings; per-mode triggers as above.
- Owner adds tasks as free text; the CEO turns it into tasks.

## Builder notes (from the read-through)

- `task_test` must not close the team's sandbox the way `run_tester` does; it tests the
  snapshot, so builders keep working.
- Parallel `task_done` calls commit the same workspace: serialise workspace commits with a
  per-run lock so git's index lock never fails a turn.
- `task_test` and `task_prepare` join the superstep like `agent_turn` (static edge into
  `hr_check`, which triggers the dispatcher once).

## Left to the builder

- Exact names of nodes, helpers and migrations; prompt wording; dialog styling within the
  existing office look; how `task_test`'s snapshot export is done (git worktree, `git archive`,
  or copy) as long as it is the recorded commit.
