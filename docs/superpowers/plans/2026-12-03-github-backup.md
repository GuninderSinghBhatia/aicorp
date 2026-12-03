# GitHub Backup Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** AI Corp uploads every project's files (full git history) to a private GitHub repo of its own, automatically.

**Architecture:** A token store and settings file (`github_account.py`), a `BackupService` (`repos/backup.py`) that creates the repo and pushes the run's host git dir with the token-safe plumbing of `repos/github.py`, hooks after commits and at run finish, API routes and a Connect card.

**Tech Stack:** Python 3.13, FastAPI, stdlib urllib/subprocess git, vanilla JS UI, pytest, node --test.

**Spec:** docs/superpowers/specs/2026-12-03-github-backup-design.md

## Global Constraints

- Token storage: keyring service `aicorp`, user `github-token`; fallback `<home>/secrets/github.token` (0600). Shown only as `…last4`.
- Accepted token shapes: `github_pat_…`, `ghp_…`.
- Settings file `<home>/github.json`: `{"owner": str, "enabled": bool}`.
- Repos always private, created with `auto_init: false`.
- Push refspec `+refs/heads/*:refs/heads/*` from `<home>/git/<run_id>`.
- Mid-run throttle: 600 s between pushes per run; a new `test.verdict` bypasses it.
- Events: `backup.pushed` {repo, url, reason, sha}, `backup.failed` {repo, reason, error}. Never the token.
- A backup never raises into a run.

## Review Focus

- Token never appears in argv, events, logs, error text (fake runner records argv; assert).
- Second backup of the same run reuses the repo (no second create; a 422 "name already exists" on create is treated as existing).
- Owner is the token's own user → `POST /user/repos`; otherwise `POST /orgs/{owner}/repos`.
- Backup switched off or no token → no-op, no event.
- Run with no git dir yet → no-op.

---

### Task 1: Token store and settings (`src/aicorp/github_account.py`)

**Produces:** `save_token(home, token) -> str`, `token(home) -> str | None`, `clear_token(home) -> bool`, `load_config(home) -> dict`, `save_config(home, owner=None, enabled=None) -> dict`, `status(home) -> dict` {connected, hint, owner, enabled, method}, `test(home, transport=None) -> dict` {ok, user, owner_kind ("user"|"org"), error}. `TokenError(ValueError)`.
- [ ] Tests `tests/test_github_account.py`: shape check rejects `sk-ant-…`; save/read/clear via file when keyring unavailable (monkeypatch `credentials._keyring` → None); status hint `…abcd`; config round-trip; test() with fake transport for user-owner and org-owner, and a 401.
- [ ] Implement, reusing `credentials._keyring`.

### Task 2: BackupService (`src/aicorp/repos/backup.py`) and events

**Produces:** `repo_name(goal: str, run_id: str) -> str`; `BackupService(settings, store, *, transport=None, git_runner=None)` with `backup(run_id, reason) -> dict | None` (sync), `on_commit(run_id) -> None` (throttled, background thread), `repo_of(run_id) -> dict | None`. `EventType.BACKUP_PUSHED`, `BACKUP_FAILED`.
- [ ] Tests `tests/test_backup.py` cover Review Focus plus: pushes the refspec, emits `backup.pushed` with URL `https://github.com/<owner>/<repo>`, failure emits `backup.failed` and returns, throttle skips a second on_commit inside 600 s unless a newer verdict exists.
- [ ] Implement with a `GitHubBackend` subclass (owner = config owner, token from Task 1).

### Task 3: Hooks and wiring

- `Services.backup` (built in `build_services`); `agent_turn.py` after the per-turn commit → `on_commit`; `graph.py` finish after the final commit → `backup(run_id, "run end")` (sync).
- [ ] Test: a fake-LLM demo run with backup enabled and fake transport/runner ends with a `backup.pushed` event (reason "run end").

### Task 4: API

`GET/POST/DELETE /api/account/github` (POST body {token?, owner?, enabled?}), `POST /api/account/github/test`, `POST /api/runs/{id}/backup`, `POST /api/backup/all` (background, sequential; progress in GET status).
- [ ] Tests in `tests/test_github_account.py` with the TestClient: save shows hint only; bad token 422; run backup 409 when not connected.

### Task 5: UI

- Connect: GitHub card (owner, token, Save, Test, Disconnect, Back up switch, Back up all + progress, host-code warning).
- state.js: `backup.pushed` / `backup.failed` → `view.backup = {url, ok, error}`; run header chip "On GitHub" link or warning; Runs list "Back up" button.
- [ ] node tests: state reducer for both events.

### Task 6: Live check

- [ ] With the owner's own token: connect, back up the demo run, see files on github.com.
