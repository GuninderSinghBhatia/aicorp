# Software factory

Medium and large coding projects run as a **software factory**: the CEO plans a task graph,
code hands ready tasks to builders, and each task is built on its own git branch, tested,
reviewed and merged. Small projects keep the plain one-builder flow, because ceremony that
does not make the result better than one good builder is waste.

Plan: `docs/superpowers/plans/2026-12-06-software-factory.md`. Feature list it answers:
`docs/software-factory-features.md`.

## When a run is a factory run

`ceo_plan` decides once and writes `run.factory` (payload: `size`). Every later step asks
`factory.is_factory()`; nothing re-decides.

| `AICORP_FACTORY` | Factory when |
|---|---|
| `auto` (default) | a one-shot code project triaged **medium** or **large** |
| `on` | every one-shot code project (also untriaged fake-model runs) |
| `off` | never |

Tasks mode and "in versions" runs are never factory runs.

## The flow

```
CEO plans tasks (depends_on, files)  ->  owner approves
      |
      v
dispatcher, every superstep:
  check_loops -> auto_assign ready tasks (deps merged, files free, tests prepared, pool < 3)
  task_prepare (tester writes each task's acceptance tests)
  agent_turn   (builders work in their own worktree on task/<id>)
  task_test    (tester: build, lint, package check, the task's visible + hidden tests, review)
  task_review  (reviewer: one combined review, or four specialists on large runs)
  task_merge   (merge into main; PR per task when GitHub is connected; conflicts -> fixer)
      |
      v
every task merged or failed -> final tester run on main -> finish
```

Task statuses: `todo -> assigned -> testing -> reviewing -> merging -> passed`, or `failed`
when its attempts run out (1 + `factory_max_fixes`). A failed test, a rejected review or an
owner send-back each count as an attempt and return the task to its builder.

### Planning

The CEO's plan prompt adds the factory rules: 2-12 tasks, each with a spec, acceptance
criteria, `depends_on` (T1, T2... by position) and `files` (paths or globs). The graph is
checked before approval: unknown ids, self-dependencies and cycles are refused with the cycle
spelled out (`cycle: T1 -> T2 -> T1`).

### Workers and collisions

- Each task gets a **git worktree** at `<home>/worktrees/<run>/<task>` on branch `task/<id>`,
  branched from `main` when the task starts. Builders' file and shell tools resolve to their
  task's worktree, so parallel builders never see each other's half-done work.
- `auto_assign` starts a ready task only when its dependencies are merged, its acceptance
  tests exist (so the builder can run them), no in-progress task claims an overlapping file
  (`fnmatch` on the globs; the board says `files busy: app/x.py (T2)`), and fewer than
  `factory_max_parallel` (3) tasks are in progress. One task per builder.
- The CEO no longer assigns tasks (code does), but can still `assign_task` a stuck task to
  another builder or `add_tasks` to split it.

### Handoffs

Agents still talk in memos, and every hand-over between stages is also a typed record
(`models/handoffs.py`), logged as a `handoff` event (schema, from, to, task, data) and shown as
an edge in the trace:

| Schema | From -> to | Carries |
|---|---|---|
| `TaskHandoff` | builder -> tester | summary, files changed, tests run, confidence, assumptions, questions |
| `TestReport` | tester -> builder | passed, what ran (with exit codes), what could not run, failures |
| `Review` | reviewer -> builder | specialty, approved, comments (file, line, blocker/minor, text) |
| `MergeReport` | factory -> CEO | merged, sha, PR number, conflicts, note |
| `SpecGap` | builder -> CEO | the question, blocking or not |

Claude Code builders end a factory turn with a `HANDOFF {...}` JSON line before
`STATUS: DONE`; a malformed one falls back to the summary alone. `STATUS: BLOCKED` with a
`QUESTION: ...` line becomes an `ask_question` call.

### Verification and review

- The per-task tester is the existing independent tester: build, lint, this task's visible
  and hidden acceptance tests on a snapshot of the task's commit, then an LLM review against
  the task's criteria. Per-task test files carry the task id in their name
  (`test_acceptance_t2_*.py`) so they can all run together once merged.
- **Package check** (`roles/deps_check.py`): packages declared in `requirements*.txt`,
  `pyproject.toml` and `package.json` are looked up on PyPI / npm. Only a 404 fails the task
  (`package does not exist: pypi:x`); an unreachable registry goes to "could not run".
- **Reviewers** (`roles/reviewers.py`): one protected `reviewer` seat outside the CEO's
  subtree, on the tester's model. Medium runs get one review covering security, tests, style
  and performance; large runs get one call per specialty. A review approves when it has no
  blocker comment; a review that cannot run counts as approved and is marked skipped.
- The final check on `main` runs the team's test command (which now includes every task's
  visible acceptance tests) and the review. It does not ask for a separate run-level suite.

### Merging

- Merges run one after another in one `task_merge` node per superstep (and a per-run lock).
- A merge conflict, or conflict markers left in the branch, sends the task to an idle
  **fixer** seat (else back to its builder) with `main` merged into the task worktree and the
  markers in place. The fixer resolves, runs the tests, and calls `task_done`; the task goes
  through test and review again.
- With GitHub connected: the task branch is pushed, a PR opened (`T2: add command`, body =
  summary + spec), then `main` pushed, which GitHub shows as the PR merged. A GitHub error
  keeps the local merge and goes in the MergeReport's note. Nothing is pushed if the merged
  tree has secret-looking content.
- `AICORP_FACTORY_MERGE_APPROVAL=1`: each merge waits for the owner (`task.merge_requested`).
  Answer at any time with `POST /api/runs/{id}/review` `{"action": "merge", "task_id": "T2",
  "approve": true|false, "note": "..."}`; when nothing else can move, the run pauses at a
  `merge_approval` checkpoint. A send-back counts as an attempt and the note reaches the
  builder.
- The kill switch stops merges (`Halted`); the task stays `merging`.

### Loops and escalation

`check_loops` runs every factory superstep:

- **Repeat detector**: the same failure fingerprint (failures with numbers and hex ids
  stripped, sorted, sha1) on two consecutive failed verdicts or rejected reviews.
- **Turn cap**: more than `factory_max_turns_per_task` (6) agent turns on the task since it
  was assigned or last escalated.

Either escalates one level, once per level: first the **CEO** (a memo with the failures and
the builder's last hand-over; it can reassign, split or answer), then the **owner** (an
`alert.raised` of kind `task_escalated`; the run keeps working on other tasks). The owner
level fires only if the problem comes back after the CEO was told. Every task memo ends with
the stop rule: hand off when your tests pass, when you are blocked (`ask_question`), or when
you have tried the same fix twice.

### Questions and uncertainty

- `ask_question(task_id, question, blocking)` (builders, fixers): a `SpecGap` to the CEO.
- `answer_question(task_id, answer, update_spec)` (CEO): a memo to the asker; with
  `update_spec` the answer is appended to the task's spec (`task.spec_updated`).
- A hand-over with low confidence or open questions also memos the CEO while the tester
  tests (the test is not delayed).
- Claude Code builders are told to confirm a library and its API exist before using them.

### Learning loop

Every failed or merged task gets **failure tags** from code signals only:
`stuck_loop` (escalated on a repeat), `missing_package`, `merge_conflict`, `review_rejected`,
`weak_test` (only hidden tests failed), `build_broken` (build or lint), `spec_ignored` (a
blocker review comment about the spec or criteria) and `wrong_assumption` (the spec was
updated by an answer). At run end the handbook call gets the tag counts and up to 20
reviewer blockers and writes CEO lessons plus **builder lessons**; a builder's first turn on
a factory task shows up to 5 of them as untrusted data.

## Settings

| Setting | Env | Default |
|---|---|---|
| `factory` | `AICORP_FACTORY` | `auto` |
| `factory_max_parallel` | | 3 |
| `factory_max_fixes` | | 2 (so 3 attempts) |
| `factory_max_turns_per_task` | | 6 |
| `factory_merge_approval` | `AICORP_FACTORY_MERGE_APPROVAL` | off |
| `deps_check` | `AICORP_DEPS_CHECK` | on |

## Events

`run.factory`, `task.reviewed`, `task.merged` (sha, pr_number, note, tags),
`task.conflict` (files, fixer), `task.escalated` (level, reason, fingerprint),
`task.spec_updated`, `task.merge_requested`, `task.merge_decided`, `agent.tools_set`
(the CEO's tools change for a factory run), `handoff`. `task.failed` carries `tags` in
factory runs.

## API and UI

- `GET /api/runs/{id}/factory`: the worker pool (`busy/max`), one card per task (status,
  dependencies, files, assignee, attempts, branch, blocked reason, review chips, merged sha,
  PR number and link, escalations, tags, cost) and totals (todo, in progress, passed, failed,
  retries, rejected reviews, escalations, cost). Event-derived, so a finished run's panel
  replays the same way.
- The office's Tasks panel (shortcut T) shows the Factory board in factory runs: columns To
  do / Building / Testing / Review / Merging / Done / Failed.
- Demo: `AICORP_FACTORY=on aicorp serve --fake` runs a scripted three-task notes app that
  shows a question to the CEO, a rejected review, a merge conflict the fixer resolves, and
  the final test on `main` (`demo/factory_script.py`, `tests/e2e/test_factory_e2e.py`).

## The 15 areas: asked vs built

| # | Area | Status |
|---|---|---|
| 1 | Work queue and planning | **Built**: event-sourced task board with factory statuses; the CEO plans tasks with criteria, `depends_on` and `files`; graph checked; only ready tasks run in parallel; clarification via `ask_question` / `answer_question`. |
| 2 | Isolated parallel workers | **Built**: a worktree and `task/<id>` branch per task, a PR per task when GitHub is connected, a pool of 3. Files are isolated; ports and dependencies are not (no containers since the owner's 2026-12-03 decision). **Not built**: Codex workers (owner's choice); workers are Claude Code on the plan or API models. |
| 3 | Shared view and collision control | **Built**: the Factory panel and API; file claims with `files busy` waits; a fixer seat for merge conflicts. |
| 4 | Structured handoffs | **Built**: five typed hand-over schemas, logged and traced. Memos remain for everything else (the spec and task plan were already typed). |
| 5 | Real verification | **Already existed** (tester runs the code, verified report, independent seat, behaviour checks against criteria); **built**: per-task tests gate every merge, "could not run" in each test report. |
| 6 | Specialist reviewers | **Built**: combined or four specialist reviews, blockers send the task back, merge only after approval. Review comments are AI Corp events and memos, not GitHub PR comments. |
| 7 | Loop limits and termination | **Built**: 2 fixes per task, stop rules in every task memo, repeat detector, turn cap, escalation builder -> CEO -> owner (the CEO is the planner). |
| 8 | Uncertainty handling | **Built**: confidence and assumptions in every hand-over, low confidence reaches the CEO, questions to the CEO, package existence check, "check the library exists" rule. **Not built**: an automatic web or docs lookup. |
| 9 | Learning loop | **Built**: failure tags on every task, tag counts and review blockers in the handbook, lessons for builders in their prompts. |
| 10 | Team design | **Already existed** (templates, HR, freezes, spawn limits); **built**: fixer and reviewer seats in factory runs. |
| 11 | Cost and safety | **Already existed** (payroll, routing, per-agent models, kill switch); **built**: per-task cost on the panel, no merge or push after the kill switch. Network restrictions were removed with Docker (owner's decision). |
| 12 | Observability | **Already existed** (traces, replay); **built**: handoff edges in traces, the Factory dashboard (queue, workers, retries, cost, pass/fail). |
| 13 | Persistence | **Already existed**: Postgres store, resume after a crash (now also clears stale worktree locks). **Built** (cloud stack, [cloud.md](cloud.md)): Redis for live wake-ups and the kill-switch mirror; Postgres stays the source of truth. |
| 14 | GitHub and local workflow | **Already existed** (connect, repo per project, README criterion, local folders); **built**: a PR per task. **Built** (cloud stack): cloud mode, where workers keep running projects while the owner is offline (docker compose on one machine; not hosted). |
| 15 | Human control and UI | **Already existed** (approval, spend cap, meetings, office, voices, desktop app); **built**: optional owner approval before each merge. **Not built**: the desktop app as a client of a cloud server ([cloud.md](cloud.md)). |
