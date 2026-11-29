# How AI Corporation works: component by component

For anyone changing the code. Each section says what a component is for, which files hold
it, how it works, the rules it must keep, and which tests cover it. Paths are relative to
`src/aicorp/` unless they start with `tests/` or `docs/`.

- [The big picture](#the-big-picture)
- [1. Event log and data](#1-event-log-and-data-bus-models)
- [2. The company engine](#2-the-company-engine-runtime)
- [3. Roles: CEO, tester, HR](#3-roles-ceo-tester-hr-roles)
- [4. Governance](#4-governance-governance)
- [5. Tools](#5-tools-tools)
- [6. Sandboxes](#6-sandboxes-workspace)
- [7. Project repos](#7-project-repos-repos)
- [8. Meetings](#8-meetings-meetings)
- [9. Models, money and accounts](#9-models-money-and-accounts)
- [10. Security](#10-security-security-redactpy)
- [11. Observability and evals](#11-observability-and-evals-observability-evals)
- [12. API server](#12-api-server-api)
- [13. The office UI](#13-the-office-ui-ui)
- [14. Command line](#14-command-line-clipy)
- [15. Tests](#15-tests)
- [Where to change things](#where-to-change-things)

---

## The big picture

One prompt goes to a CEO agent; a company of AI agents delivers the result. The owner acts
as the client: hands over a goal, approves the org chart the CEO proposes, and gets a
deliverable that an independent tester has checked.

```
 owner ──goal──► CEO plans ──► owner approves org ──► team hired
   ▲                                                       │
   │                                        agents take turns: memos, files,
 office UI ◄── live event stream ◄── EVENT LOG ◄── shell, tests, hiring
   │                                                       │
 approve · speak in meetings ·              CEO declares done ──► independent tester
 message the CEO · kill                                              │
                                              verdict ──► HR report + handbook lessons
```

Four ideas hold the design together:

1. **Event-first.** Every state change is an immutable event in one append-only log. Budgets,
   the office view, replay and metrics are all computed from it.
2. **Agents are data, the graph is fixed.** An agent is a row (role, team, model, budget,
   tools). One generic worker runs any agent, so hiring never changes the workflow.
3. **Governance before action.** One gate guards every model call and every tool call: kill
   switch, retired agent, agent budget, company cap.
4. **Independent verification.** The tester sits outside the CEO's chain of command. Its
   verdict lives only in the event log, where no agent can edit it.

### One run, step by step

1. The owner types a goal in the office's prompt bar (or `aicorp run "<goal>"`).
2. `ceo_plan`: the CEO turns the goal into an **org proposal**: seats (role, team, model,
   budget, tools), a testable spec, acceptance criteria and a test command. An
   `org.forecast` event estimates the cost.
3. `human_gate`: the run pauses (LangGraph `interrupt()`) until the owner approves or rejects.
4. `apply_org`: agents are hired as rows; protected seats (tester, HR) are added outside
   the CEO's chain.
5. Work loop: the dispatcher gives a turn to every agent with unread memos, several at once.
   Agents read memos, write files, run commands and tests in sandboxes, send memos, hire
   sub-agents. Meetings happen at set points; the owner can speak, or message the CEO at any
   time.
6. The CEO declares the deliverable done. The **tester** runs the real tests (including
   hidden ones) and a model review against the acceptance criteria. A failure goes back to
   the team (up to `max_tester_retries`).
7. The run ends: HR writes a final report and up to three lessons for the company handbook.

---

## 1. Event log and data (`bus/`, `models/`)

**Purpose.** The single source of truth, plus the data shapes everyone shares.

**Files.**
- `models/`: pydantic models. `run.py` (a project and its status), `org.py` (`AgentSpec`,
  `Limits`, `OWNER`, `SYSTEM`), `memos.py`, `events.py` (`EventType`, about 60 types such as
  `run.started`, `agent.hired`, `memo.sent`, `llm.call`, `tool.call`, `test.verdict`,
  `budget.charged`, `meeting.message`, `killswitch.engaged`), `budget.py`, `meeting.py`,
  `evals.py`.
- `bus/store.py` (SQLite) and `bus/store_pg.py` (Postgres, chosen by `AICORP_DATABASE_URL`),
  behind one `Store` contract (`bus/contracts.py`). `bus/factory.py` picks one.
- `bus/event_log.py`: `emit()` and `query()`.
- `bus/hashchain.py`: per-run hash chain.
- `bus/replay.py`: `snapshot()` rebuilds the company at any event.
- `bus/migrations/`: SQL schema.

**How it works.** Every write (hire, memo, charge, status change) goes through the store,
which emits an event in the same transaction. Each event stores
`hash = sha256(prev_hash + canonical event)`, so the log is a chain. Database triggers
refuse `UPDATE` and `DELETE` on events.

**Rules.** Never change state without an event. Never edit or delete events. Replay must
need no model call and no graph.

**Tests.** `tests/test_bus*.py`, `test_replay*.py`, `test_audit*.py`, `test_store_pg*.py`
(Postgres tests skip without a database).

---

## 2. The company engine (`runtime/`)

**Purpose.** Runs the workflow: planning, approval, hiring, the work loop, testing, the end.

**Files and how they work.**
- `graph.py`: the fixed LangGraph graph:
  `ceo_plan → human_gate (interrupt) → apply_org → dispatcher ⇄ agent_turn (parallel) →
  tester_branch → finish`.
- `dispatcher.py`: each superstep, picks the active, non-protected agents with unread memos
  that the gate would let work, and fans out `agent_turn` for each (LangGraph `Send`). If
  nobody has work and the CEO has not declared done, it nudges the CEO (at most
  `max_idle_nudges`), then fails the run as stalled. Owner memos (messages to the CEO) wake
  the CEO the same way.
- `agent_turn.py`: one agent's turn. It loads the agent's unread memos, builds the prompt,
  and loops: governed model call → run the requested tools → append results, up to
  `max_steps_per_agent_turn`. The model's reply message is kept unchanged in the history
  (needed for replaying thinking blocks).
- `llm.py`: the only way to call a model (`governed_call`). It checks the gate, reserves the
  worst case (estimated input plus `max_tokens_per_call` output, priced for the dearest
  model that might answer, server-side fallbacks included), calls, records an `llm.call`
  event, then charges the real usage. Also: retries with backoff and jitter, per-call
  timeouts, `FallbackLLM` (`AICORP_MODEL_FALLBACK`), and `RoutingLLM`, which sends
  `chatgpt:` models to `chatgpt_llm.py` and everything else through LangChain
  (`LangChainLLM` / `anthropic_chat_model`).
- `chatgpt_llm.py`: turns on the owner's ChatGPT plan (see section 9).
- `cache.py`: response cache for tests and evals (`AICORP_LLM_CACHE`).
- `fake_llm.py` plus `demo/`: scripted models for `--fake` (todo, URL shortener, content
  studio), so a whole company runs offline for free.
- `checkpoint.py`, `resume.py`: LangGraph checkpoints, so `aicorp resume` continues a run
  after a crash.
- `queue.py`, `worker_cli.py`: a durable job queue in the database. `aicorp submit` queues;
  `aicorp worker --parallel N` claims jobs atomically, with a lease and heartbeat so a dead
  worker's job is taken over.
- `company.py`, `run_ops.py`: `Company.start / approve / respond` and `end_run`, used by
  the CLI and the API.

**Rules.** Hard limits: `max_depth` 2, `max_agents` 12, `max_children_per_agent` 4,
`max_steps_per_agent_turn` 15, `max_supersteps` 60, `max_tester_retries` 3
(`models/org.py: Limits`).

**Tests.** `tests/test_runtime*.py`, `test_dispatcher*.py`, `test_agent_turn*.py`,
`test_queue*.py`, `test_resume*.py`, `tests/e2e/`.

---

## 3. Roles: CEO, tester, HR (`roles/`)

- **CEO** (`ceo.py`, `prompts.py`): builds the planning prompt (goal, template, relevant
  handbook lessons as untrusted data) and parses the reply into an `OrgProposal`: seats, spec,
  acceptance criteria, a test command for code or a rubric for content. With `--template
  auto` it first picks a template.
- **Templates** (`roles/templates/*.yaml`, `templates_store.py`, `template_cli.py`): ready
  companies (`code_company`, `content_studio`) with seat prompts and budgets. A finished run
  can be saved as a template; templates export and import with secrets scrubbed, and imported
  prompts are treated as untrusted.
- **Tester** (`tester.py`, `tools/test_runner.py`): protected and outside the CEO's chain.
  It copies the workspace, runs the real test command in its own sandbox (real exit code),
  runs the hidden tests the team never sees, then has a model review the work against the
  criteria. It records `test.verdict` with the commit and the git tree hash it tested.
  A failure goes back to the team as a memo.
- **HR** (`hr.py`): protected. Reports on spend per team, freezes hiring at
  `freeze_on_fraction` (80%) of the cap and lifts it under `freeze_off_fraction` (70%),
  marks agents idle after `idle_after_supersteps` and retires them after
  `retire_after_idle_supersteps`, and writes the final report.
- **Handbook** (`handbook.py`): at the end of a run HR makes one gated call to write up to
  three short lessons (`handbook.entry`). The CEO reads the relevant ones when it plans.

**Tests.** `tests/test_ceo*.py`, `test_tester*.py`, `test_verdict_integrity.py`,
`test_hr*.py`, `test_handbook*.py`, `test_templates*.py`.

---

## 4. Governance (`governance/`)

- `gate.py`: `gate.check(agent)` before every model and tool call, in order: kill switch,
  retired agent, agent budget, company cap. Raises `Halted` (stop the run) or `TurnAborted`
  (stop this turn).
- `ledger.py`: `reserve → settle / release`. A call reserves its worst-case cost first, so
  concurrent calls can never overshoot the agent budget or the company cap. Sandbox runtime
  is charged here too. `budget_reserve_fraction` of the cap is never handed out.
- `killswitch.py`: `engage(run)` sets a database flag and an in-memory mirror. The next gate
  check halts, so a run stops within one model call.
- `hiring.py`: the `hire` tool. Checks depth, headcount, `can_hire`, the freeze, and that
  the parent hands down part of its own budget. Retiring re-parents the agent's reports.
- `policies.py`: which roles may use which tools (least privilege); sandbox hooks.

**Rules.** Nothing may call a model or run a tool without passing the gate. Budgets are hard
caps, not advice.

**Tests.** `tests/test_governance*.py`, `test_hiring*.py`, `test_killswitch*.py`.

---

## 5. Tools (`tools/`)

An agent asks for tools by name; `registry.py` checks the agent's allowlist and the
role policy, runs the tool, emits `tool.call` (or `tool.denied`), and wraps the output as
untrusted data before the model sees it.

| Tool group | File | What it does |
|---|---|---|
| Memos | `memo_tools.py` | `send_memo` (typed: task, spec_gap, review, status, question, answer, decision). Memos point to files; they do not paste content. |
| Files | `workspace.py` | `read_file`, `write_file`, `list_files` in the run's git workspace (`workspace/manager.py`); path traversal blocked; writes become `artifact.written`. |
| Shell | `shell.py` | `run_shell`, always inside a sandbox, with a timeout and an output cap. |
| Tests | `test_runner.py` | `run_tests`: the spec's test command, real exit code. |
| Org | `org_tools.py` | `hire`, `retire`, `request_budget`, `declare_done` (CEO). |
| Sandboxes | `sandbox_tools.py` | Own-sandbox create, exec, read, write, destroy (off unless `AICORP_SANDBOX_TOOLS=1`). |
| Repos | `repo_tools.py` | Branch, commit and push, open a pull request; the CEO creates and merges (off unless `AICORP_REPO_BACKEND` is set). |

High-risk tools need the owner's approval (`security/policy.py`); secrets in tool arguments
are refused.

**Tests.** `tests/test_tools*.py`, `test_shell*.py`, `test_test_runner*.py`.

---

## 6. Sandboxes (`workspace/`)

- `sandbox.py`: `SandboxManager` hands out sandboxes. `DockerSandbox` runs commands in a
  container (image `aicorp-sandbox:py313`): user 1000, read-only root, all capabilities
  dropped, no-new-privileges, seccomp, pids limit, no swap, `--network none`, CPU, memory,
  time and scratch-disk limits, and no secrets in the environment. `SubprocessSandbox` is
  the dev fallback (agent code runs on the host; the run records `isolated: false`).
- Per-agent mode (`AICORP_SANDBOX_PER_AGENT=1`): each agent gets its own container
  (`aicorp-<run>-<agent>`), with the project folder shared and `/scratch` private. The
  tester always has its own. Limit hits emit `sandbox.limit_hit`. Containers are labelled,
  and orphans of crashed runs are removed (`gc_orphans`).
- Billing: `MeteredSandbox` charges container time to the agent through the ledger.
- `egress.py`: an allowlisting HTTP/CONNECT proxy for optional network access
  (`AICORP_SANDBOX_NETWORK_ALLOW`). **Known issue:** it cannot work on Docker Desktop
  (the proxy binds to the VM's gateway, and `--internal` networks cannot reach the host).
  It fails closed.

**Tests.** `tests/test_sandbox*.py` (Docker integration tests skip without a daemon).

---

## 7. Project repos (`repos/`)

`manager.py` (`RepoManager`) owns one repo per project, with a local bare-repo backend
(`local.py`) or GitHub (`github.py`). Builders push branches and open pull requests; the CEO
may merge only when the tester's latest passing verdict covered exactly the pull request's
content (the tested git tree must equal the head's tree, re-read and pinned at merge time).
Limits on commits per run and pushes per hour. The GitHub token lives only in the host-side
manager; it is dropped at run end or on the kill switch. The GitHub backend is refused when
agent code would run on the host.

**Tests.** `tests/test_repo*.py` (GitHub through a fake transport).

---

## 8. Meetings (`meetings/`)

At set triggers (`after_planning`, `first_build`, `before_delivery`; choose with
`AICORP_MEETINGS`) the participants speak in rounds (`meeting_max_rounds`, default 2). The
owner has a seat: the run pauses on an interrupt until the owner speaks (text or
push-to-talk voice in the UI), skips, or skips all later meetings. The CEO closes with a
decision (`meeting.decision`). Speech is redacted and length-capped.

**Tests.** `tests/test_meetings*.py`.

---

## 9. Models, money and accounts

- `config.py`: `Settings` (from env vars, `<home>/routing.json` and `<home>/models.json`),
  the price table (Claude list prices; `chatgpt:` models use a notional $1 / $4 per million
  tokens so budgets still cap work), default models (Claude Opus 5.5 for CEO and tester,
  Claude Haiku 5.5 for everyone else), and thinking effort per role.
- `economics/forecast.py`: the cost estimate shown before approval (expected, low to high,
  per seat), from the price table and past runs.
- `economics/routing.py`: `aicorp routing suggest/apply` picks the cheapest model per role
  that keeps the eval pass rate.
- **Claude** (`credentials.py`, `account.py`): **Sign in with Claude** runs Anthropic's
  own CLI login (`ant auth login`), which opens Anthropic's sign-in page in the browser and
  saves a Console profile that the SDK reads on its own (AI Corp never sees a secret; only
  from the computer running the server; `ant auth logout` signs out). Or an API key.
  Precedence: `ANTHROPIC_API_KEY`, else a saved key in the OS keyring (owner-only file
  fallback), else the sign-in profile. Calls use the official `anthropic` SDK
  client inside `ChatAnthropic`: adaptive thinking with an effort level, no sampling
  parameters, Anthropic's server-side fallback on Opus 5.5 (the answer is billed at the
  model that served it), and refusals raised as `ModelRefused`. A Claude Pro/Max subscription
  cannot be used: Anthropic allows apps like this one only API keys.
- **ChatGPT** (`chatgpt.py`): OpenAI's "Sign in with ChatGPT" plan usage for locally run
  apps. `start()` builds OpenAI's authorize URL (dynamic registration, PKCE S256, state,
  nonce, a stable `ext_agent_host_id`, redirect to `http://127.0.0.1:<port>/auth/callback`).
  `finish()` checks the state, exchanges the code, verifies the ID token (signature from
  OpenAI's published keys, issuer, audience, expiry, nonce) and the
  `chatgpt.tokens.use.direct` permission, and saves the credential record owner-only in
  `<home>/secrets/chatgpt.json`. `access_token()` refreshes before expiry (rotating refresh
  token, serialized); `sign_out()` revokes. `runtime/chatgpt_llm.py` runs turns on the
  Responses API with `store: false`, `stream: true`, system text in `instructions`, the
  whole history in `input`, and tools grouped in one namespace; a turn counts only after
  `response.completed`, and usage-limit failures are reported plainly.
- `account.py`: the Connect panel's logic: what is connected, models per seat (Claude and
  the ChatGPT account's own model list), a tiny test call, and `require_connected`, which
  refuses to start a project when a seat's provider is not connected.

**Tests.** `tests/test_claude_account.py`, `test_chatgpt_auth.py`, `test_chatgpt_llm.py`,
`test_chatgpt_account.py`, `test_runtime_llm.py`, `test_forecast*.py`, `test_routing*.py`.

---

## 10. Security (`security/`, `redact.py`)

- `auth.py`: on a non-loopback bind the server needs `AICORP_API_TOKEN` (bearer header, or
  a cookie set by opening `/?token=<t>` once); per-client rate limits; constant-time compares.
- `untrusted.py`: every tool result, handbook lesson and imported prompt reaches a model
  inside a marked untrusted-data block (prompt-injection defence).
- `policy.py`: least-privilege tools per role; high-risk tools need the owner's approval.
- `audit.py`: `aicorp audit <run>` re-verifies the hash chain (exit 1 if tampered).
- `redact.py`: scrubs API keys, tokens and registered secrets from every log line, event and
  model-visible text.
- The API also checks `Host` and `Origin` and requires JSON bodies on writes (no cross-site
  posts), and UI files are served with `Cache-Control: no-cache`.

**Tests.** `tests/test_security*.py`, `test_auth*.py`, `test_redact*.py`, `test_ui_static.py`.

---

## 11. Observability and evals (`observability/`, `evals/`)

- `observability/metrics.py`: tokens, dollars, calls, errors, retries, fallbacks, hires and
  alerts, folded from the event log (spend per agent matches the ledger). Served at
  `/api/metrics` and `/api/runs/{id}/metrics`, shown in the office's Metrics panel and by
  `aicorp metrics`.
- `observability/tracing.py`: OpenTelemetry, one trace per run with spans per agent turn and
  model call (`AICORP_OTEL_EXPORTER=none|console|otlp`); alerts on spend
  (`AICORP_SPEND_ALERT_FRACTION`) and on failed runs.
- `evals/`: 30 golden code tasks across difficulty levels plus 3 rubric-scored content
  tasks (`tasks.py`, `content.py`); the runner adds hidden tests after a run; `dataset.py`
  exports run traces; `gate.py` fails CI when the pass rate drops or cost or tokens rise past
  `evals/baseline.json`; `forecast_check.py` scores forecasts against actual spend.

**Tests.** `tests/test_observability.py`, `test_tracing*.py`, `test_evals*.py`.

---

## 12. API server (`api/`)

- `app.py`: `create_app()` builds the FastAPI app: run routes (start, get, events, SSE
  stream, org, memos, snapshot, approve, say, **message**, kill), the guard middleware, and
  the static UI at `/` (one page). `aicorp serve` runs it on 127.0.0.1:8765.
- `runner.py`: `ThreadRunController` runs each action (start, approve, say) in a background
  thread with its own services; at most one action per run at a time (`Busy`).
  `message()` drops an owner memo in the CEO's inbox (409 unless the team is working).
- `account.py`: `/api/account*`, `/api/account/chatgpt/*` and the `/auth/callback` page.
- `library.py`: templates, handbook, forecast. `voice.py`: voice configuration.
- `schemas.py`, `contracts.py`: request and response models; the `RunController` contract.
- The live stream (`/api/runs/{id}/stream`) is Server-Sent Events of the event log,
  resumable with `Last-Event-ID`.

**Tests.** `tests/test_api*.py`, `test_owner_message.py`.

---

## 13. The office UI (`ui/`)

One page, plain ES modules, no build step.

- `index.html`, `styles.css`: the page. Toolbar (goal, status, sandboxes, spend, action
  items, replay, 2D toggle, kill), the side menu (Runs, Connect, Library, Metrics, plus the
  project's Team, Activity, Meeting, Org, Costs, Memos, Sandbox, Repo, Verdict), the
  office floor, and the **prompt bar** (New project / Message the CEO).
- `app.js`: boot (lobby when no project is open, live with `?run=`, replay with
  `?replay=`), the panels, the prompt bar, the approval dialog, meetings, replay, kill.
- `state.js`: folds events into the company state (must match `bus/replay.py`
  exactly; a test compares them). `feed.js`: the activity feed. `live.js`: the SSE client.
  `api.js`: fetch wrappers. `office.js`: small pure helpers. `sprites.js`: the flat floor's
  SVG pixel art and shared palettes. `voice/`: push-to-talk and spoken lines.
- **The living office** (`iso/`):
  - `map.js`: the floor plan from the org (rooms under the back wall, team areas below,
    more rows to fill the screen).
  - `behaviour.js`: where each agent belongs, as a pure function of the state (desk, meeting
    seat, break room, gone), plus errands (memo deliveries, the tester collecting work).
  - `path.js`, `geom.js`: grid pathfinding and the straight-on view's geometry.
  - `art.js`: all tiles, furniture and characters (front, back and side), drawn in code.
  - `scene.js`: the canvas loop (sleeps when nothing moves), walking, camera, depth order,
    click targets. A reload or a replay jump snaps everyone to their place.
  - The **2D view** toggle keeps the flat floor; the page falls back to it if the canvas fails.

**Tests.** `tests/ui/*.test.mjs` (run by `tests/test_ui_js.py`).

---

## 14. Command line (`cli.py`)

The same powers from a terminal: `run`, `approve`, `say`, `kill`, `events`, `org`, `replay`,
`audit`, `metrics`, `resume`, `serve`, `submit` / `worker` / `jobs`, `forecast`, `routing`,
`handbook`, `templates` / `save-template` / `template-export` / `template-import`, `eval` /
`eval-results`, and `account` (status, set-key, clear-key, test). The full table is in
`README.md`.

---

## 15. Tests

- `uv run pytest -q`: about 1,340 tests, about 10 minutes, all with the fake model.
  Docker and Postgres integration tests skip when those are not available.
- `node --test tests/ui/*.test.mjs`: the office UI's pure modules.
- `uv run ruff check src tests`: lint.
- Shared fixtures (`tests/conftest.py`): an isolated data dir, every role on the fake model,
  and an in-memory keyring with `ant` profiles switched off, so tests never touch real
  credentials.

---

## Where to change things

| You want to… | Start in |
|---|---|
| Change what the CEO proposes | `roles/ceo.py`, `roles/prompts.py`, `roles/templates/*.yaml` |
| Add a tool for agents | `tools/` (register it in `tools/registry.py`, allow it in `governance/policies.py`) |
| Add a model provider | `runtime/llm.py` (`RoutingLLM`), `config.py` (prices), `account.py` (Connect) |
| Change budgets or limits | `models/org.py` (`Limits`), `config.py`, `governance/ledger.py` |
| Change how the tester judges | `roles/tester.py`, `tools/test_runner.py` |
| Add an event type | `models/events.py`, then `ui/office.js` `EVENT_TYPES`, `ui/state.js` and `bus/replay.py` |
| Change the office look or behaviour | `ui/iso/` (art, map, behaviour, scene) |
| Add a panel | `ui/index.html` (rail button and panel), `ui/app.js` (`TABS`, `TAB_TITLE`, `TAB_LOADERS`) |
| Change sandbox limits | `config.py` (`sandbox_*`), `workspace/sandbox.py` |

See also `README.md` (commands), `docs/GUIDE.md` (user guide), `docs/decisions.md`
(design decisions), `CHANGELOG.md`, `docs/claude-connect-plan.md`.
