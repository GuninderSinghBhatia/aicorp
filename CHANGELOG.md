# Changelog

## [Unreleased]

### Desktop app only (2026-12-08)
- **Removed the cloud stack** (owner's decision): AI Corp is a desktop app only. Gone: cloud mode (`AICORP_MODE`), the Redis live layer (`AICORP_REDIS_URL`, the `cloud` extra), the docker compose stack (`Dockerfile`, `docker/`), the cloud-mode notice in the page, `request_id` on run starts, and `mode` in `GET /api/health`. The local job queue, `aicorp worker` and the optional Postgres store stay.
- **Desktop splash**: the loading card no longer jiggles; a small office building lights up while the server starts.
- **Prompt bar**: one row of choices above the prompt; the prompt box shows no scroll arrows; "New project / Message the CEO" appears only when there is a CEO to message.
- **Attach files to a new project**: an Attach button on the prompt bar opens the system file picker (any folder, several files at once), and files can be dropped on the bar; each shows as a chip you can remove. They go into the project as `attachments/<name>` in its first commit and the goal names them, so every agent reads them. `aicorp run --attach FILE` does the same. Up to 20 files of 20 MB; secrets files (`.env`, keys) and text holding a known key format are refused. Routes: `POST /api/attachments`, `DELETE /api/attachments/{id}`, `attachments` on `POST /api/runs`.

### Codex builders and API-key builders (2026-12-06, docs/superpowers/specs/2026-12-06-codex-builders-design.md)
- **Codex builders**: builder seats on a ChatGPT model run each turn as a real Codex session (`codex exec --json`) in the project folder, resumed next turn, with the same prompt, kill switch, budget, commit, report and tester as Claude Code builders. Sign in with your own `codex login`; the Connect panel's Codex card shows the status.
- **Builders on API keys**: `anthropic:` builders run as Claude Code with your Console key, `openai:` builders as Codex with your OpenAI key, each key handed only to that process's environment. Without the CLI they keep the classic loop. Plan builders never inherit any API key.
- **OpenAI API key**: saved like the Claude key (OS keyring, else an owner-only file) from the Connect panel or `aicorp account set-key --provider openai`; OpenAI models become selectable for any seat (`langchain-openai` added).

### Cloud stack (2026-12-06; removed 2026-12-08)
- **Cloud mode** (`AICORP_MODE=cloud`): the API hands start, approve, say, review and resume to the durable job queue and `aicorp worker` processes run them, so projects keep running with the browser closed. Requires Postgres (`AICORP_DATABASE_URL`) and `AICORP_API_TOKEN`; the server says which is missing. Run starts are idempotent per `request_id`.
- **API keys only in cloud**: seats on the Claude plan or ChatGPT plan login are refused (HTTP 400, workers refuse them too); a real run needs `ANTHROPIC_API_KEY`. The fake demo (`AICORP_FAKE=1`) needs no key.
- **Redis live layer** (`AICORP_REDIS_URL`, optional extra `cloud`): event streams wake on new events instead of polling, the kill switch is mirrored for workers in other containers, idle workers wake when a job is queued. Redis is never the source of truth; when it is down everything falls back to the event log.
- **docker compose stack** (`docker/compose.yaml`, `Dockerfile`): Postgres 17, Redis 7, the API and two workers on `127.0.0.1`; `docker/.env.example` for the secrets. `GET /api/health` reports `mode`, `workers` and `api_key`; the page shows a cloud-mode notice.

### Software factory (2026-12-06, docs/software-factory.md)
- Medium and large one-shot code projects run as a **software factory** (`AICORP_FACTORY=auto|on|off`): the CEO plans a task graph (`depends_on`, `files`; cycles refused), code hands ready tasks to free builders (pool of 3, file claims, one task per builder), and each task is built in its own git worktree on `task/<id>`, tested by the independent tester, reviewed (one combined review, or four specialists on large runs) and merged into `main`. Small projects keep the one-builder flow.
- Merges run one at a time; a conflict goes to a **fixer** seat with the markers in its worktree. With GitHub connected each task gets its own PR. Optional owner approval per merge (`AICORP_FACTORY_MERGE_APPROVAL`, `{"action": "merge"}` on `POST /api/runs/{id}/review`).
- **Typed handoffs** (`TaskHandoff`, `TestReport`, `Review`, `MergeReport`, `SpecGap`) logged as `handoff` events and shown in the trace.
- **Loop limits**: 2 fixes per task, a repeat detector and a turn cap escalate a stuck task to the CEO, then to the owner. Builders `ask_question`; the CEO `answer_question`s, optionally into the spec. A package-existence check fails tasks that import packages PyPI or npm do not have.
- **Learning loop**: failure tags on every task; the handbook writes builder lessons that reach builders' prompts.
- **Factory panel** in the office (Tasks, shortcut T) and `GET /api/runs/{id}/factory`: queue, workers, retries, reviews, PRs, cost per task. Demo: `AICORP_FACTORY=on aicorp serve --fake`.

### Work modes (2026-12-04, docs/superpowers/specs/2026-12-04-work-modes-design.md)
- **Build a project in versions**: the CEO plans a 2–4 version roadmap (basic first, full last); each version is tested (earlier versions' tests as regression tests) and the owner says when to build the next (`version_review`: continue with feedback, or stop).
- **Complete tasks**: many separate tasks in one run, on an event-sourced task board (`task.*` events, `assign_task` / `add_tasks` / `task_done` tools). Each task is tested on its own commit snapshot, in parallel with building; failures go back to the builder. The owner can add tasks mid-run or at the `tasks_review`, or finish.
- **Meetings are agents only**: one short round, no owner seat, notes under Decided / Who / Cut / Risks.
- API: `mode` / `style` on `POST /api/runs` and in run summaries; `POST /api/runs/{id}/review`; `GET`/`POST /api/runs/{id}/tasks`. CLI: `aicorp run --mode tasks|--versions`, `aicorp review`.
- Office UI: the prompt bar's mode choices (remembered), roadmap / task list in the approval dialog, **Version ready** and **Tasks done** dialogs, the task board in the Tasks panel, a notes card in the meeting panel, and the mode in the Runs list.

### Changed
- **No budget on a plan** (owner's decision 2026-12-04): calls on a Claude plan or ChatGPT plan seat cost $0 in the ledger, so those seats are never stopped by a seat budget or the company cap. API seats keep both. The desktop app's default seats are on the Claude plan.

### Fixed
- Claude plan seats: Claude Code refused every CEO turn ("can't resolve reference #/$defs/RoleProposal"); tool schemas' `$defs` now sit at the root of the reply schema.

### Removed
- **The living office** (the animated pixel canvas, `ui/iso/`, owner's decision 2026-12-03): the flat office floor is the only view; the 2D/living-office toggle and the zoom controls are gone.
- **Docker sandbox** (owner's decision, 2026-12-03): projects are cloned from GitHub and run on the owner's own machine, so AI Corp no longer isolates agent code in containers. Gone: `DockerSandbox`, the egress allowlist proxy (`workspace/egress.py`), container-time billing (`MeteredSandbox`, `ledger.charge_sandbox`), orphan-container clean-up, the `docker/` image, the CI image build, and the settings `AICORP_SANDBOX`, `AICORP_SANDBOX_NETWORK_ALLOW`, `sandbox_image`, `sandbox_cpus`, `sandbox_memory`, `sandbox_usd_per_second`, `sandbox_network_name`. Agent and tester commands always run in the project folder on this computer with an allowlisted environment (no keys or tokens); per-agent sandboxes keep their own scratch folders and the time and workspace-size limits. The tester still runs every check, and `hidden_isolated` is now always false (the verified report says so). The GitHub repo tools no longer require Docker.

### Added
- **Desktop app for Windows** (docs/superpowers/specs/2026-12-04-desktop-app-design.md, packaging/README.md): `packaging\build.ps1` makes `AI-Corp-Setup-<version>.exe`, a per-user installer with a pinned CPython 3.13 and MinGit (SHA-256 checked) and exactly `uv.lock`'s dependencies. `AI Corp.exe` (Rust: tao + wry) opens the office in its own window, runs `python -m aicorp serve` on 127.0.0.1:8770 (a free port if taken) inside a job object so closing or killing the app stops every process it started, keeps one instance, shows a splash and a failure page with the server log, sends outside links to the browser, and asks before closing during a running project. Desktop mode (`AICORP_DESKTOP=1`): its own keyring service `aicorp-desktop`, `PIP_REQUIRE_VIRTUALENV` for agent commands plus a prompt line about project venvs, **Interrupted** runs with `POST /api/runs/{id}/resume` and a **Resume** button, **Open folder** on a run, and ChatGPT sign-in that opens the real URL first. `python -m aicorp` now works (`aicorp/__main__.py`).

- **Agent personas and listening in** (docs/agent-voice-and-meetings.md). Every agent has a persona (name, voice, up to two quirks, tones, catchphrase limit, its own read-aloud voice). The CEO writes them in its proposal, and HR fills in missing ones, replaces near-duplicates and gives sub-agents a toned-down copy of their parent's style. Personas are stored with the org chart and the owner can edit them (select a person, then **Persona**). They are style only: they shape a memo's optional `say` line (`agent.said`, shown in the **Team chat** room) and meeting speech, never the work. Agents' chatter no longer rides the office's event stream: open a room in the Meeting panel to stream it, and close it to stop. Read-aloud is opt-in and reads only the open room. Chimes sound only for a decision you need to make, a hiring freeze and the run ending.

- **Traces** (docs/observability.md): one run = one trace, folded from the event log. Agent turns, CEO planning, meetings, the tester, HR payroll reports and finish are **spans** (`span.started` / `span.ended`); every event written inside one points at it through `parent_event_id`. New views: who managed whom (org tree), who handed off to whom (memo edges as delegate / report / handoff / system), a span timeline, cost per agent / team / model, one agent's activity, and failures with the first failure, its span chain, handoff loops and unfinished spans. Shown in a new **Trace** panel in the office, `aicorp trace <run_id> [--agent NAME] [--json]`, and read-only `/api/traces/...` routes. JSON log lines written inside a span carry `trace_id`, `span_id`, `span` and `agent_id`.

- **Local workspace folders** (docs/local-workspace.md): choose where a project works on your PC (Options → Where it works, `aicorp run --folder PATH [--existing] [--init-git]`, or `folder` in `POST /api/runs`). "A new folder on my PC" makes `<parent>/<project-slug>/` and the team writes there. "My existing code" works on a copy of the folder's last commit and hands the work back as a branch `aicorp/<task>-<id>` in your repo; your files, branch and uncommitted changes are never touched, and `git init` plus a snapshot (without secrets) only happens with your consent. Folders are checked first (exists, writable, not a drive, the home folder, a system or credentials folder or AI Corp's own data). A **Files** panel shows the absolute path (open it in the file manager or VS Code), the files and every create / edit / delete with the agent who made it. New events `workspace.changed` and `workspace.handed_back`; each seated agent's desk shows the file it last wrote. New routes under `/api/folders/*` and `/api/runs/{id}/files|folder/open|handback`. Deletes ask first by default: a committed file the team removes is put back and listed under **Deletes waiting for you** (Delete / Keep). **Dry run** stages the work and writes it to your folder (or hands back the branch) only when you click **Apply**, after showing the planned changes and diffs. New events `workspace.delete_held`, `workspace.delete_decided` and `workspace.applied`; routes `/api/runs/{id}/deletes|planned|files/diff|apply`; `aicorp run --dry-run --allow-deletes` and `aicorp folder`. Fixed: the activity feed showed "changed 0 files" for every file change, because the feed dropped the event's file list.
- **GitHub integration** (docs/github-integration.md): Connect GitHub (device sign-in, or a token), one private repo per project created by AI Corp, agents' branch / PR / tester-gated merge flow on it, uploads to `aicorp/snapshot` and at run end to `main`, no uploads after the kill switch, `VERIFIED_REPORT.md` in every project, and a README-with-run-steps criterion in every code review.
- **One page: the office.** The office is the start page (with no project open it is an empty office); the home page and `/dashboard/` are gone. A **prompt bar** under the floor starts a new project, or (while a project's team is working) sends a **message to the CEO**, which the CEO reads on its next turn (`POST /api/runs/{id}/message`: a memo from the owner). The side menu gains **Runs**, **Connect**, **Library** and **Metrics** panels.
- **Sign in with Claude**: a button in Connect runs Anthropic's own Console sign-in (`ant auth login`, which opens Anthropic's page in the browser and saves a profile the SDK reads). Only from the computer running the server; never started twice; any stale key in the environment is kept from the login; Sign out runs `ant auth logout`. The API key stays available under "Use an API key instead".
- **Connect ChatGPT** ("Sign in with ChatGPT", OpenAI's documented plan-usage flow for locally run apps): OpenAI's own sign-in in the owner's browser with PKCE, dynamic registration and a loopback callback at `http://127.0.0.1:<port>/auth/callback`; the ID token is verified (signature, issuer, audience, expiry, nonce) and the plan permission checked; tokens are kept owner-only in `<home>/secrets/chatgpt.json`, refreshed before expiry (rotating refresh token) and revoked on sign-out. Seats can use `chatgpt:<model>` models from the account's own list; turns go to the Responses API with `store: false`, `stream: true`, instructions instead of system messages and tools in one namespace, and usage-limit failures are reported plainly. Budgets charge a notional $1 / $4 per million tokens.

- **Connect your Claude account** (docs/claude-connect-plan.md, Path A). A Claude account panel on the home screen: paste a Claude Console API key (stored in the OS keyring, never in the database, logs, events, prompts or sandboxes; only `sk-ant-…last4` is shown), or sign in with Anthropic's CLI (`ant auth login`), which is detected but never read. "Test connection" makes one tiny Claude Haiku 5.5 call and shows its latency and cost. Models and thinking effort per seat (CEO, tester, everyone else) are saved to `<home>/models.json`. CLI: `aicorp account [status|set-key|clear-key|test]`; `set-key` reads a hidden prompt, never argv. Precedence: `ANTHROPIC_API_KEY` > saved key > `ant` profile.
- Claude models run through `langchain-anthropic` with the official `anthropic` SDK client: adaptive thinking with an effort level per role (CEO and tester medium, everyone else low), no sampling parameters, and Anthropic's server-side fallback (`fallbacks: "default"`) on Opus 5.5. A reply served by a fallback model is billed at that model's price and emits `llm.fallback`; the reservation prices the possible fallback models in. A refusal (`stop_reason: "refusal"`) raises `ModelRefused`, which the configured fallback model (`AICORP_MODEL_FALLBACK`) can then answer.
- Starting a real run (UI, `aicorp run`) without a Claude credential is refused up front with instructions, instead of failing at the first agent turn. `--fake` runs never need one.
- **The living office** (docs/superpowers/specs/2026-11-29-living-office-design.md): the office floor is now a pixel-art canvas (a straight-on grid seen from a little above, filling the screen) where agents walk around because of what the run does: hires walk in, workers type, memo senders walk to the recipient, meetings gather at the table with speech bubbles, idle agents go to the break room, the tester collects the work and shows the verdict, retirees walk out, and the kill switch freezes everyone under a red light. Positions come from the event log, so a reload or a replay jump puts everyone in place without replaying walks; replay plays walks at the replay speed. Click agents, the memo board, the meeting room, the task board or your seat; drag to pan, zoom, follow someone. Art is drawn in code (no image files, no new dependency, `ui/iso/`). The loop sleeps when nothing moves and when the tab is hidden; reduced motion skips walking. A **2D view** toggle keeps the flat floor, and the page falls back to it if the canvas cannot start.
- UI files are served with `Cache-Control: no-cache` (revalidated each load), so an upgrade never mixes a cached old page with new scripts.
- Office UI: a **New run** button at the top of the side menu (shortcut `N`) opens a panel with goal, template and budget, so you can hand the company a new project without leaving the office. Ctrl+Enter starts it and the page jumps to the new run.

- **Claude plan seats (personal use, not approved by Anthropic)** (docs/claude-connect-plan.md, Path B). `claude-plan:<model>` models run each agent turn through the owner's own Claude Code CLI (`claude -p`) on their Pro/Max plan. AI Corp never signs in or touches a token: the owner runs `claude auth login`, and the Connect panel's new **Claude plan** card reads `claude auth status --json` (plan type only, never the email or organisation). Claude Code runs nothing itself (`--tools ""`, `--strict-mcp-config`, `--setting-sources ""`, `--safe-mode`, `--no-session-persistence`, an empty working directory); tool calls come back as structured output (`--json-schema`, each action's arguments checked against its own schema) and run through AI Corp's gate. Any API key in the environment is kept from the CLI. Guardrails: runs with plan seats are refused off loopback, plan calls run one at a time per process (`claude_plan_concurrency`), `aicorp worker --parallel` above 1 is refused. Budgets charge the same model's API list price. Not signed in and usage limit reached are reported plainly and not retried; overloaded and timeouts are retried. A **Test** button makes one tiny Haiku 5.5 turn and shows what it would have cost on the API.

### Changed
- Default models: Claude Opus 5.5 for the CEO and the tester (was Sonnet 5.5), Claude Haiku 5.5 for everyone else.
- The price table holds Claude list prices (it held placeholders): Opus 5.5 $4 / $20, Sonnet 5.5 $2 / $10, Haiku 5.5 $0.10 / $0.50 per million tokens; Opus 5, Opus 4.8 and Sonnet 5 were added.
- Meetings, HR reports and the handbook read only the text blocks of a reply, so thinking blocks never leak into what they say.

### Not verified
- No call reached the real Claude API: every request shape (headers, thinking, effort, fallbacks, replayed thinking and fallback blocks, refusals) is tested against a mock transport. The `ant auth login` path is untested end to end (the CLI is not installed on the dev machine).
- Claude plan seats were tried for real on a Pro plan (the test call and a two-turn tool loop on Haiku 5.5 and Sonnet 5.5), but no full run has used them yet. Haiku 5.5 sometimes tries an action as a direct tool once before using structured output (one wasted internal turn); Sonnet 5.5 did not. The usage-limit message was not seen for real, so it is matched on Claude Code's wording and HTTP 429.

## [0.7.0] V7 sandboxes, GitHub repos, calmer office (2026-11-19)

### Added
- Per-agent sandboxes (`AICORP_SANDBOX_PER_AGENT=1`): each agent gets its own container, the tester always its own, with only the project folder shared. Limits for CPU, memory, per-command time and scratch disk; hitting one kills the command and emits `sandbox.limit_hit`. No network unless an allowlist is set (`AICORP_SANDBOX_NETWORK_ALLOW`), enforced by an allowlisting proxy that refuses raw IPs, private addresses and unlisted ports. No secrets inside. Docker sandbox runtime is billed to the agent like tokens, so it counts toward the budget cap, the hiring freeze and the payroll report.
- Sandbox tools for builders and fixers (`AICORP_SANDBOX_TOOLS=1`): `sandbox_create`, `sandbox_exec`, `sandbox_read`, `sandbox_write`, `sandbox_destroy`, each limited to the caller's own sandbox. HR destroys an agent's sandbox when it retires; the kill switch and the end of a run destroy them all.
- A repo per project (`AICORP_REPO_BACKEND=local|github`): the CEO creates it (`repo_create`), builders and fixers branch, push and open pull requests, and the CEO merges only when the independent tester's latest passing verdict names exactly the pull request's head commit. Limits on commits per run and pushes per hour. The GitHub token lives only in the host-side repo manager, never in a sandbox, event, prompt or log, and is dropped when the run ends or the kill switch fires. A local bare-repo backend runs the same flow offline.
- Office UI: a side menu (an icon rail with live badges and one slide-out panel at a time) replaces the three fixed columns, so the floor has the full width; panels deep-link by URL hash. Pixel polish: a break room, memo envelopes that fly between desks, bubbles that stay inside their rooms.

- Office UI panels for the new modules: **Sandbox** (each agent's sandbox, limits, billing, limit hits, state, a warning for host-mode code) and **Repo** (the project repo, branches, pushes, pull requests with tester status, refusals with reasons, access revoked). The icons appear only once a run produces such events.

### Changed
- Both modules are off by default; with them off nothing in a run changes.
- The tester's verdict now records the commit and branch it ran on.

### Fixed (from the V7 review)
- The merge gate compares CONTENT, not commit ids: the tester records the git tree hash of the work tree it tested, and a merge needs that to equal the tree of the pull request's head (re-read at merge time and pinned, so a branch that moves in between is refused). Before this, the tester's own commit and the runtime's auto-commits meant a merge could never succeed, and edits made after a push could have let an untested commit through.
- The GitHub backend is refused when agent code would run on the host (it could read the token), and files are scanned for secrets before a push.
- The tester always has its own sandbox, even with per-agent sandboxes off.
- The egress proxy needs a per-run credential, rewrites the Host header and sits on a network where containers cannot reach each other.
- Sandbox containers are billed for their whole lifetime (background processes included), the project folder has a disk limit, and orphaned containers are labelled and cleaned up when a worker starts.

### Not verified
- Nothing was run against a Docker daemon or real GitHub on the dev machine; the Docker network wiring and the GitHub REST calls are covered by argv and fake-transport tests only (see docs/decisions.md).

## [0.6.0] V6 scale and polish (2026-11-19)

### Added
- Concurrent runs: a durable job queue in the store's database (`aicorp submit`, `aicorp worker [--parallel N]`, `aicorp jobs`). Claims are atomic across processes, one job per run at a time, a lease and heartbeat let another worker take over a dead worker's job and resume from its checkpoint. `job.queued`, `job.claimed` and `job.done` events keep each run's hash chain intact. Concurrent runs keep separate budgets, agents, workspaces and logs (proved by tests, including two worker processes that never double-claim and a kill that stops only its own run).
- Cost forecast before approval (`org.forecast`): expected cost with a low-to-high band, per seat, from the price table and past runs, with no LLM call. It shows in the approval dialog, the CLI approval screen, `aicorp forecast <run_id>` and `/api/runs/<id>/forecast`. Evals record forecast against actual spend and report the hit rate.
- Per-role model routing from eval data: `aicorp routing show|suggest|apply` writes `<home>/routing.json`, which later runs use below explicit `AICORP_MODEL_*` variables (`routing.applied` event).
- Company handbook: at run end HR writes up to three short lessons (one gated, charged call, `handbook.entry` events); the CEO reads relevant ones when planning, shown as untrusted data. `aicorp handbook`.
- Template export and import with secrets scrubbed (`aicorp template-export`, `template-import`, `aicorp templates`), imported seat prompts treated as untrusted; the office UI has a company library (templates and handbook) and a template picker on the start screen.
- `docs/GUIDE.md`: a user guide from the first run to concurrent workers.

### Fixed
- False "stalled" runs on Windows: pytest walks every ancestor directory of its target, so scratch directories created and deleted in `%TEMP%` broke the tester of any run whose workspace was also under `%TEMP%`. Scratch directories now live under `<home>/tmp`.
- A tooltip overlapped the "Independent" room sign in the office view.

## [0.5.0] V5 production grade (2026-11-19)

### Added
- Persistence: Postgres store and LangGraph Postgres checkpointer behind one switch (`AICORP_DATABASE_URL`), SQL migrations in `bus/migrations/`, append-only events enforced in the database; SQLite stays the default.
- Hash-chained event log per run (`hash = sha256(prev_hash + canonical event)`) and `aicorp audit <run_id>` to verify it.
- Security: every tool result reaches a model redacted and wrapped in a marked untrusted-data block; per-role least-privilege tools; high-risk tool uses need the owner's approval; secrets in tool arguments are refused; API and UI auth (bearer token or a cookie from `/?token=`), required on non-loopback binds; per-client rate limits; dependency scanning (`pip-audit`) in CI.
- Hardened sandbox: non-root user (uid 1000), read-only root with a tmpfs `/tmp`, all capabilities dropped, no-new-privileges, Docker's default or a custom seccomp profile (`AICORP_SANDBOX_SECCOMP`), pids limit, no swap, optional gVisor (`AICORP_SANDBOX_RUNTIME=runsc`).
- Observability: OpenTelemetry traces (one trace per run, spans per agent turn and LLM call; `AICORP_OTEL_EXPORTER=none|console|otlp`), `aicorp metrics [run_id]` folded from the event log (spend per agent matches the ledger), spend and run-failure alerts, and a dashboard at `/dashboard/`.
- Caching and reliability: LLM response cache for tests and evals (`AICORP_LLM_CACHE`), provider prompt caching, retries with backoff and jitter, per-call timeouts, a fallback model (`AICORP_MODEL_FALLBACK`, `llm.fallback` event), idempotent tool replays, and `aicorp resume <run_id>` after a crash or restart.
- Evals: 30 golden code tasks across difficulty levels plus 3 rubric-scored content tasks, run traces exported as a dataset, a regression gate (`python -m aicorp.evals.gate`) against `evals/baseline.json`.
- CI (`.github/workflows/ci.yml`): ruff, tests with the fake LLM, pip-audit, sandbox image build, eval smoke run and the regression gate.
- Office UI pixel-art restyle (owner's request): office floor with a kanban wall, memo board, CEO office and owner seat, meeting room, team areas with a desk per agent, independent tester/HR room and a sandbox rack; activity feed and pixel font.

## [0.4.0] V4 office UI and voice (2026-11-17)

### Added
- `aicorp serve`: FastAPI on 127.0.0.1:8765 with REST for runs, org, memos, approvals, meeting speech and kill, and a Server-Sent Events stream of the event log (resume with Last-Event-ID).
- Office UI (plain HTML + ES modules, no build step): team rooms with seated agents and live status, the owner's seat, the protected tester and HR apart from the CEO's teams, memo bubbles, org chart, cost panel with the hiring freeze, verdict, approval dialog, meeting view with the owner's input box, a big kill button with in-page confirmation, and replay with a scrubber.
- Voice in meetings: push-to-talk speech to text for the owner and spoken agent lines (browser Web Speech API; `/api/voice/config`).
- Replay: `aicorp replay` and `/api/runs/{id}/snapshot` rebuild the company at any event from the log alone, with no LLM, graph or provider client.
- One written set of folding rules (docs/event-stream.md) implemented in Python and JavaScript; a parity test requires identical snapshots on recorded runs, every prefix and a malformed-events fixture. The UI's run state comes only from the event stream.

### Fixed
- Kill now ends a run parked at the approval gate or a meeting seat (it never reached another gate check).
- Agents no longer show as working while the company waits on the owner.
- Pytest runs inside a run get a private temp dir (intermittent "stalled" runs under load).
- `--fake --demo shortener` fits its $0.50 cap again (it runs without meetings).
- From the V4 review: Host allowlist and Origin / JSON checks on the no-auth local server (DNS rebinding, CSRF), approve needs an explicit body, budgets must be finite and at most $1000, replay pages through every event, push-to-talk fixes, both reducers agree on malformed payloads.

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
