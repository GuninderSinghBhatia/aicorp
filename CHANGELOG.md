# Changelog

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
