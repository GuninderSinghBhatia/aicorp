# GitHub backup: every project's files in a private GitHub repo

Status: built (2026-12-03), approved by the owner; the live check against real GitHub is pending the owner's token.

## Intent

The owner wants to reach every project's files from anywhere. Today the files a run
produces live only on this computer (`<home>/workspaces/<run_id>`). After this change AI
Corp itself uploads each project to its own private GitHub repo, automatically, for every
kind of company, without depending on any agent's choices.

## What exists

- Every run's folder is already a git work tree. Its history lives outside the folder at
  `<home>/git/<run_id>` (agents cannot touch it), and the host commits after every agent
  turn (`runtime/agent_turn.py`) and when the run ends (`runtime/graph.py`). Host git runs
  with hooks, fsmonitor, system and global config switched off (`workspace/manager.py`).
- V7's agent repo flow (`repos/`, `tools/repo_tools.py`): agents create a repo, push
  branches, open PRs, merge after the tester. Configured by environment variables only,
  tested only against a fake GitHub, refused when agent code runs on the host.
  `repos/github.py` has the safe token plumbing to reuse: token only in API headers and in
  one git subprocess's environment, never in argv, URLs, events or logs; errors scrubbed.

## Goals

- **Connect GitHub once in the Connect panel:** a GitHub card with the account or
  organisation name, a token field, Test, Disconnect, and a "Back up projects to GitHub"
  switch. The token is stored like the Claude key: OS keyring, else an owner-only file under
  `<home>/secrets/`; only `github_…last4` is ever shown.
- **One private repo per project**, created on the first backup, named from the goal plus a
  short run id (e.g. `todo-app-with-tests-01m8y4`). Repos are always private.
- **Automatic uploads** of the run's full git history (all branches, so every snapshot):
  after each tester verdict, at most every 10 minutes while agents work, and when the run
  ends (finished, failed, or stopped by the kill switch).
- **Past projects too:** "Back up now" on a run, and "Back up all past projects" in the
  GitHub card.
- **Visible:** the run header shows a small "On GitHub" link to the repo, or a warning when
  the last upload failed and why. Each upload is an event (`backup.pushed` /
  `backup.failed`) so the Activity feed and replay show it.

## Non-goals

- No change to V7's agent repo flow. It stays as it is, configured by environment variables.
- No GitHub sign-in button (an OAuth app needs registering and hosting); a pasted token.
- No two-way sync: edits made on GitHub do not flow back.

## Anti-goals (failures even if it works)

- A token reaching an agent, a sandbox, a prompt, an event, a log or a URL.
- A backup failure that slows, breaks or stops a run.
- A public repo, ever.

## Constraints

- **Agent code currently runs on this computer** (Docker is not running), so an agent's
  code could read anything this Windows user can, the stored token included. The backup
  can't prevent that; it limits the damage. The card tells the owner to use a **dedicated
  GitHub organisation** (free) for AI Corp and a **fine-grained token limited to that
  organisation** (Administration and Contents: read and write). Then the worst a rogue
  agent could do is touch AI Corp's own project repos, never the owner's other repos.
  The card shows this warning while agent code runs on the host. Unlike V7's agent flow,
  backup is allowed without Docker, because AI Corp (not an agent) does the uploading.
- Uploads run in a background thread, one at a time per run, with timeouts; GitHub rate
  limits and errors become `backup.failed`, never an exception in the run.
- GitHub push protection may reject a push that contains a secret; that is reported as a
  failure with GitHub's reason.

## Approaches

- **A. AI Corp backs up each project itself (picked by the owner).** Reliable for every
  file and every company type; needs no Docker; agents never see the token.
- B. Agents push through V7's flow. Depends on agents doing it every time; the content
  company has no repo tools; needs Docker.
- C. A cloud-drive folder sync. Not GitHub; no version history.

## Design

- `credentials`: GitHub token save / status / clear next to the Claude key (keyring user
  `github-token`; file `<home>/secrets/github.token`). Shape check: `github_pat_…`, `ghp_…`.
- `repos/backup.py` (new): `BackupService` with `backup(run_id, reason)`: ensures the repo
  (`POST /orgs/{owner}/repos`, or `POST /user/repos` when the owner is the token's own
  user), then pushes `+refs/heads/*:refs/heads/*` from `<home>/git/<run_id>` using
  `GitHubBackend`'s token-safe git runner. Remembers the repo per run (from its
  `backup.pushed` event). Debounced and serialized per run.
- Triggers: `test.verdict` events, the per-turn commit (throttled to every 10 minutes),
  `end_run` (all terminal statuses, the kill switch included).
- API: `GET/POST/DELETE /api/account/github` (status, save token + owner, disconnect),
  `POST /api/account/github/test`, `PUT /api/account/github/backup` (on/off),
  `POST /api/runs/{id}/backup`, `POST /api/backup/all`.
- UI: the GitHub card in Connect; the run header chip; "Back up now" in the Runs list.

## Testing

- Unit tests with the fake HTTP transport and a fake git runner: repo creation (user and
  org), push refspec, token never in argv/events/logs, errors scrubbed, failures become
  `backup.failed` and never raise, debounce, kill-switch backup.
- A **live check against real GitHub** with the owner's token on a throwaway repo: create,
  push, see the files on github.com. The owner creates the token; AI Corp never does.

## Left to the builder

Exact repo-name slugging, event payload fields, chip styling, the debounce mechanism,
what "Back up all" does when many runs exist (sequential, with progress in the card).

## Update (2026-12-03): built to docs/github-integration.md

The owner then asked for the full spec in docs/github-integration.md. Built: "Connect GitHub"
(GitHub's device sign-in, a pasted token as fallback), one repo per project in the
connected account created by AI Corp and used by the agents' branch / PR / tester-gated
merge flow, the latest state on `aicorp/snapshot` and the final state on `main` when no PR
was merged, no uploads after the kill switch, VERIFIED_REPORT.md written at run end, and a
README-with-run-steps criterion in every code review.

**Decided by the owner: no cloud deployment.** AI Corp runs locally; the owner downloads
(clones) a project's repo from GitHub and runs it on their own machine.
