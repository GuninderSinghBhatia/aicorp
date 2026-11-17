# Changelog

## [0.3.0] V3 meetings, tester hardening, second domain (2026-11-17)

### Added
- Meetings: agenda, participants, round-robin, max_rounds, a human seat via `interrupt()` after each round (`aicorp say "<words>" | --skip`), `meeting.decision` event and decision memo to the CEO; triggers after planning, after the first working build and before delivery (`AICORP_MEETINGS`).
- Tester: acceptance tests written from the frozen spec right after approval, a hidden subset kept outside every workspace, build and lint checks, LLM review only after deterministic checks, retry limit; rubric tester for non-code output (rubric shown at approval).
- Content studio template (script writer, video editor, social manager) and `--template auto`: the CEO selects the template from the prompt (`org.template_selected`).
- Sandbox: every command goes through `Sandbox`; Docker per run with no network and CPU/memory limits (`AICORP_SANDBOX=docker|subprocess|auto`), subprocess runner kept as the dev fallback.
- `aicorp run --fake --demo content`: the same engine designs a content company.

### Fixed (from the V3 review)
- Team code could fake a green verdict: the tester and eval hidden suites now run pytest via `python -I` and a bootstrap that imports the real pytest first, with plugin autoload off and a JUnit report that must agree with the exit code; build and lint also use `python -I`.
- A code verdict passed with no acceptance suite; it now fails closed, and a failed preparation is recorded as `test.prepared` with an error.
- The tester re-read the template at verdict time; the domain is now frozen in `test.prepared` at approval.
- Team background processes could change the workspace during testing: the tester stops the run's sandbox first and checks the kill switch before each command.
- Eval hidden tests ran on the host; they now run in the run's sandbox from a read-only mount.
- Host git ran inside an agent-writable `.git`: the git dir now lives at `<home>/git/<run_id>` with hooks, fsmonitor, submodules and system/global config disabled and a minimal environment.
- Containers that mount the hidden tests now mount the workspace read-only, so team code cannot copy them out.
- A before-delivery meeting decision was ignored: the CEO reads it before the tester runs, and follow-up work puts delivery on hold once.

## [0.2.0] V2 living org (2026-11-16)

### Added
- Recursive hiring: `hire` / `request_retire` tools with every denial rule (can_hire, max_children, max_depth, max_agents, freeze, budget carved from the parent, tool subset, role/model/name validation); property tests prove no hire sequence exceeds the limits.
- Hierarchical budgets: company -> team -> agent; hires carve from the parent, retirements refund in-flight-aware.
- HR: protected agent outside the CEO subtree; hiring freeze at 80% (off under 70%), idle -> retired for hired agents with no open threads, retirement summary memo to the parent, payroll reports (periodic + final).
- Collaboration: typed peer-to-peer memos (task, spec_gap, question, answer, review, status, decision), `team:<name>` fan-out, thread replies, artifact-id refs, memo size and rate limits, spec-gap flow.
- Templates: `aicorp save-template` / `templates` / `run --template`, `aicorp org` tree with budgets, status and spend.
- Evals: 10 golden tasks with hidden tests, `aicorp eval` / `eval-results`, results table with pass, $, tokens, wall time, hires, memos, tester retries.
- `aicorp run --fake --demo shortener --budget 0.5`: spec gap, hire, HR freeze and a denied hire in one run.

## [0.1.0] V1 skeleton company (2026-11-15)

### Added
- Event-first core: append-only SQLite event log (triggers block UPDATE/DELETE), store whose mutations emit their events in the same transaction.
- Governance: budget ledger with a price table, hard cap via per-call worst-case reservations, gate (kill switch -> retired -> agent budget -> company cap) before every LLM and tool call, cross-process kill switch.
- LangGraph runtime: ceo_plan -> human_gate (interrupt) -> apply_org -> dispatcher <-> agent_turn (parallel Send) -> tester_branch -> finish, SQLite checkpointer, resume from a fresh process.
- Roles and tools: CEO org proposal (planner, builder, fixer), protected independent tester (real test exit code first, then LLM review), per-run git workspace, path sandbox, allowlisted-env subprocess shell, run_tests hardened against conftest/ini overrides.
- CLI: `aicorp run | approve | kill | events`, `--fake` scripted demo company, JSON logs in `<AICORP_HOME>/aicorp.log`.
- Fake-LLM end-to-end tests for every V1 acceptance check.

### Fixed (from the V1 review)
- Budget could overshoot the cap (single large call, parallel turns, missing usage).
- Shell commands inherited API keys; secrets reached the event log.
- Kill did not stop long shell commands; a crash mid-graph left runs non-terminal; aborted turns consumed memos; git commit races; tester review read files after team code ran; the CEO could pick an arbitrary test command.
