# Decisions

Owner decisions live in `docs/MASTER_PROMPT.md` Part B section 8. This file records the
builder's calls: choices the docs left open.

## V1, Phase 0 (Lead)

- builder's call: project lives at `D:\aicorp`, uv cache on `D:\uv-cache`, Python 3.13, because the owner keeps projects and venvs on D:.
- builder's call: CLI uses argparse (no extra dependency) because V1 has four commands.
- builder's call: `company_id == run_id` in V1 because there is one company per run until templates and concurrency arrive.
- builder's call: events get an integer `seq` (autoincrement) besides the ULID `id`, because polling "by id" needs a strictly monotonic key and ULIDs created in the same millisecond are not ordered.
- builder's call: mutating Store methods emit their own events in the same transaction, so "every state change emits an event" is enforced in one place instead of in every caller.
- builder's call: `EventLog.subscribe` is a sync polling iterator in V1 (Part C allows polling); async pub/sub comes in V4.
- builder's call: added event types `run.done_declared` (CEO's `declare_done` tool) and `org.rejected` (owner says no at the gate).
- builder's call: one `governed_call()` function (runtime/llm.py) is the only path to an LLM: gate check, call, `llm.call` event, ledger charge. Tools go through `ToolRegistry.execute`, which also checks the gate first.
- builder's call: `LLMClient.call` takes the AgentSpec (not just a model string) so the fake LLM can script responses per agent.
- builder's call: the tester is not in the CEO's proposal; `apply_org` always adds it outside the CEO subtree so the CEO cannot shape or omit it.
- builder's call: V1 tester = deterministic test command (real exit code) then one LLM review via a private `submit_review` tool; passed = exit 0 AND review passed. Writing its own tests and hidden tests are V3.
- builder's call: the verdict lives only in the append-only event log (`test.verdict`), so no agent tool can edit it.
- builder's call: placeholder model prices in `config.py`, overridable with `AICORP_PRICES`; unknown models get an expensive default so they can never run free.
- builder's call: the FakeLLM lives in the package (`aicorp.runtime.fake_llm`) so `aicorp run --fake` demos the whole flow without API keys. No API keys were present on the build machine.
- builder's call: no transcript carry-over between turns; each turn is built from system prompt + inbox + workspace file list (Part B advice 3).
- builder's call: when no agent has unread memos and the CEO has not declared done, the dispatcher nudges the CEO (max 3), then fails the run.
- builder's call: 10% of the company cap is held back as reserve; agent budgets are scaled to fit the rest.
- builder's call: Windows subprocess shell; `python` in commands resolves to the aicorp interpreter (it has pytest) by prepending its directory to PATH.

## V1, fix phase (after review)

- builder's call: hard cap by reservation. Each LLM call reserves its worst case (chars/3 input tokens + `max_tokens_per_call` output) atomically before calling and settles actual usage after; missing usage is charged at the reserved estimate. Once a reservation is refused the run (or agent) reads as exhausted.
- builder's call: shell and test commands get an allowlisted environment (no secret-looking variables, no AICORP_*); stored outputs are redacted (`aicorp.redact`).
- builder's call: tests count as green only with exit 0, a pytest summary line and at least one passed test; pytest runs with `--noconftest` and an empty external ini.
- builder's call: `test_command` must be `python -m pytest` with plain args; no shell metacharacters.
- builder's call: max_tester_retries = retries after the first attempt (1 + N attempts).
- builder's call: the V1 tester is a function, not a separate compiled graph; it gets only the frozen spec and workspace snapshot (taken before running team code) and never sees memos. Revisit in V3.
- builder's call: approval-time editing of the org chart is deferred to the V4 UI; V1 approves or rejects with a note.

### Known V1 risks (closed in V3 by the Docker sandbox)
- Subprocess commands are NOT a security boundary. Agent code with `run_shell` (or tests it writes) can read and write files outside the workspace, including the governance database (budgets, kill flag, forged verdict events). V1 treats builder and fixer agents as trusted; V3 runs generated code in a container that mounts only the workspace.
- Detached background processes started by agent code can outlive a command or a kill.

## V2, Phase 0 (Lead)

- builder's call: budgets are carved, not pooled. A hire moves `budget_usd` from the caller to the child (`budget.allocated` on both); retirement refunds the unspent part to the parent. A team's budget is the sum of its non-retired members' allocations, so company >= teams >= agents holds by construction.
- builder's call: `hire` is denied unless the caller keeps `hire_reserve_fraction` (10%) of its remaining budget.
- builder's call: hired sub-agents may get any subset of the caller's tools except `declare_done` (CEO only).
- builder's call: `max_agents` counts every non-retired agent, including CEO, tester and HR.
- builder's call: retiring an agent re-parents its children to its parent.
- builder's call: one HR agent per company, protected, outside the CEO subtree. HR policy is deterministic code run in a new `hr_check` node after every superstep; the HR LLM only writes payroll reports (`hr.report` event).
- builder's call: `send_memo` moved to `tools/memo_tools.py` so the Hiring and Collaboration streams own separate files.
- builder's call: superstep is mirrored on the run row and stamped on agents (`last_active_superstep`) for idle detection.
- builder's call: added event types `budget.allocated`, `hr.report`, `template.saved`; added tables/columns via an in-place migration in `SqliteDb._migrate`.
- builder's call: eval results live in an `eval_results` table in the same DB, keyed by `eval_run_id` and git commit.

## V2, fix phase (after review)

- builder's call: hire requests are validated: roles ceo/tester/hr are not hirable, max_children is capped at limits.max_children_per_agent, the model must be the role default or the caller's, names are lowercase identifiers unique case-insensitively.
- builder's call: the hiring freeze is also checked against live spend at hire time, not only in hr_check.
- builder's call: `depth` is the depth at hire; `HiringManager.effective_depth()` walks the parent chain after re-parenting. Re-parenting may exceed the grandparent's max_children (it is not a hire).
- builder's call: retirement refunds budget - spent - in-flight reservations. Settle is never clamped: actual usage is always charged.
- builder's call: HR idles any non-protected, non-CEO agent, but only retires agents hired during the run (depth >= 2) and never while they have an open thread. Idle -> active emits `agent.reactivated`. A final payroll report is written in `finish`.
- builder's call: saved templates never persist hired sub-agents' prompts; seat prompts from saved templates are shown to the next CEO as labelled untrusted text. save-template refuses to overwrite without `--force`.
- builder's call: eval hidden tests must agree between the exit code and a JUnit XML report written outside the workspace.
- builder's call: the one-run V2 demo (`--demo shortener --budget 0.5`) bills the planner's review call as a large call so company spend crosses 80%; with fixed per-call fake usage, agents' own budgets would otherwise run out first.

### Known V2 risks
- A provider that ignores `max_tokens` (or a far-off input estimate) can push one call past its reservation; spend is charged truthfully, so an agent can overrun its own budget by one call. The company cap check then stops further calls.
- In subprocess mode agents with run_shell can read eval task files and the hidden-test dir; closed by the V3 Docker sandbox.
## V3, Phase 0 (Lead)

- builder's call: one interrupt per graph execution. `meeting_node` runs one round, asks the owner once, then loops to itself for the next round, because LangGraph replays a node from the top on resume and matches multiple interrupts by call order. All `meetings.*` functions are idempotent (they check the event log).
- builder's call: meeting speech uses a side identity (`<name>@meeting`, `ceo@select`) for the LLM call. Budget and gate still apply to the real agent id; scripted fake companies keep their main scripts.
- builder's call: `Company.respond(run_id, {"say": ...} | {"skip": True})` answers a meeting seat; `RunReport.pending` exposes the waiting interrupt. `aicorp run --yes` approves and skips the owner's meeting seats; `aicorp say` answers one.
- builder's call: meetings are on by default (`AICORP_MEETINGS`, default all three triggers); unit tests turn them off in the shared fixture and opt in where tested.
- builder's call: the tester prepares acceptance tests right after approval (`tester_prepare` node); the hidden subset lives in `<home>/tester/<run_id>/hidden`, outside every workspace and never mounted into team containers.
- builder's call: every command goes through `workspace/sandbox.Sandbox` (subprocess dev fallback, Docker per run). `AICORP_SANDBOX=subprocess|docker|auto`.
- builder's call: `--template auto` lets the CEO pick the template (`org.template_selected` event); the default stays `code_company`.
- builder's call: ruff added as a dependency for the tester's lint check.

## V3, Phase 2 (integration)

- builder's call: eval runs turn meetings off. Evals are unattended and measure the company, not the owner.
- builder's call: the `run_tests` tool.call event carries `tests_ok` and `exit_code` parsed from the full output; the `first_build` meeting trigger reads them, not the 500-char preview.
- builder's call: `aicorp run --fake --demo content` defaults to `--template auto` so the demo shows the CEO choosing the content studio; every other run still defaults to `code_company`.
- builder's call: a closed stdin at the approval or meeting prompt (EOF; `NUL` reports as a TTY on Windows) is "no one is there", not a rejection or a skip: the CLI prints the `aicorp approve` / `aicorp say` commands instead.
- builder's call: the tester takes its prompt from the run's template (`content_studio`'s rubric scorer for content runs). The CEO keeps the code_company base prompt, because it exists before `--template auto` picks a template; the domain still reaches it through the planning messages.
- builder's call: a workspace commit includes only what `git add -A` staged. Agents write in parallel, so a file written after `add` waits for the next commit instead of failing this one.
- builder's call: `SubprocessSandbox.mount_path` stays as is; `test_runner.sandbox_mount_path` falls back to the host dir for subprocess sandboxes (dev only).

## V3, Phase 4 (review fixes)

- builder's call: a code verdict with no tester-written acceptance suite fails (fail closed). The scripted demo companies script `tester@prepare` with a two-file suite, so both the visible and the hidden subset get one file.
- builder's call: the run's domain is frozen in the `test.prepared` event; no `test.prepared` means "code".
- builder's call: isolated pytest runs use a generated bootstrap (`python -I`, real pytest imported before the workspace is appended to sys.path) and a JUnit cross-check. Residual risk: team code imported by the tests runs in the pytest process and could still rewrite the report; Docker plus V5 hardening is the real boundary.
- builder's call: the host git dir lives at `<home>/git/<run_id>` (never mounted); legacy in-tree `.git` dirs are migrated on open.
- builder's call: after a before-delivery meeting where the CEO assigns more work, delivery is put on hold once per run (bounded), then the tester runs.
- builder's call: `test.verdict` and `test.prepared` carry `hidden_isolated` (true only under Docker); in subprocess mode the hidden dir is a plain host path.


## V4, Phase 0 (Lead)

- builder's call: the UI derives run state ONLY from the event stream. One set of folding rules (docs/event-stream.md) is implemented twice: `bus/replay.py` (Python, used by `aicorp replay` and `/api/runs/{id}/snapshot`) and `ui/state.js` (browser). An integration test folds the same recorded event logs (tests/fixtures/v4_*.events.json) with both and requires identical snapshots.
- builder's call: Server-Sent Events, not WebSocket, for the event stream: one direction is enough (owner actions are plain POSTs), it reconnects with `Last-Event-ID`, and it needs no extra dependency.
- builder's call: the UI is plain HTML + ES modules served by FastAPI from `src/aicorp/ui` (no npm, no build step). JavaScript unit tests run with `node --test`.
- builder's call: voice runs in the browser (Web Speech API): no audio reaches the server and no speech API key is needed. Recognised text is sent as a normal meeting answer (`/say` with `source: "voice"`).
- builder's call: API actions run in background threads, one at a time per run; kill never waits for that lock. `Company.start` takes an optional `run_id` so the API can answer before planning finishes.
- builder's call: `aicorp serve` binds to 127.0.0.1 by default; V4 has no auth (V5).
- builder's call: `--fake --demo shortener` runs without meetings: the one-run V2 demo is calibrated for a $0.50 cap and three meetings' speech pushed it past the cap before the tester ran (a V3 regression found while recording the V4 fixtures).

## V4, Phase 2-4 (integration, review fixes)

- builder's call: the live stream polls the event log (every 0.25 s per SSE client, off the event loop) instead of the in-process pub/sub Part C 2.3 sketches: one code path for runs driven by this server, by the CLI or by another process, and no fan-out state to keep consistent. Revisit if many viewers watch one run (V6).
- builder's call: the stream sends `end` only when the run is terminal, no API action of this server is running for it, and no new event arrived for 1 s (a run driven by another process writes its last events after the terminal one).
- builder's call: `aicorp serve` trusts only the owner's tab and local tools (no auth until V5): a Host allowlist (127.0.0.1, localhost, ::1 and an explicit --host) against DNS rebinding; state-changing requests must be JSON and, when they carry an Origin, come from an allowed host (no cross-site form or fetch posts); approve needs an explicit {"approved": ...} body.
- builder's call: a run budget must be a finite number, at most $1000 (API and CLI); inf / NaN would switch the company cap and the HR freeze off.
- builder's call: kill from the API ends a killed run as halted right away only when it is parked on an unanswered owner prompt (approval gate or meeting seat), read from the event log; a run mid-work (here or in another process) halts at its next gate check.
- builder's call: while the company waits on the owner (a pending interrupt) or the run is killed, every agent shows as idle (activity rule 2b).
- builder's call: wrongly typed payload values fold as if missing; both reducers follow one written rule and a malformed-events fixture checks parity.
- builder's call: voice wording: no audio reaches the aicorp server, but Chrome and Edge's built-in recogniser sends microphone audio to the browser vendor's cloud. Push-to-talk listens only while a meeting seat waits for the owner and never takes Space from buttons or links.
- builder's call: every pytest run inside a run (team run_tests, tester, eval hidden suites) gets a private --basetemp, so concurrent pytest processes cannot prune each other's temp dirs (the intermittent "stalled" runs).


## V5, Phase 0 (Lead)

- builder's call: one store factory (`bus/factory.py open_store`) and one checkpointer factory (`runtime/checkpoint.py`); `AICORP_DATABASE_URL=postgresql://...` switches events, agents, memos, ledger and the LangGraph checkpointer to Postgres together. Unset = SQLite (dev and every test).
- builder's call: the hash chain is per run (`prev_hash`, `hash = sha256(prev_hash + canonical(event))`), computed inside the same insert transaction. Per-run chains keep concurrent runs (V6) from contending on one global tail.
- builder's call: the Lead pre-wired every V5 hook into the shared files so no two streams edit the same file: `security.untrusted.wrap_tool_result` (agent_turn), `security.policy.check_tool_use` (registry, after argument validation), `security.auth.RequestGuard` (API middleware), `observability.tracing.span/after_llm_call` (agent_turn, governed_call), `observability.api.router` and `/dashboard/`, `runtime.llm.make_llm` (services), `runtime.resume.cmd_resume`, CLI `audit | metrics | resume`. All default to pass-through until their stream lands.
- builder's call: `LLMResponse` gains `cached` and `fallback_from`; `governed_call` records both on `llm.call` and emits `llm.fallback`. A cached response is still charged at its original usage, so eval cost numbers stay comparable.
- builder's call: browser auth uses an HttpOnly same-site cookie set by opening `/?token=<t>` once, because `EventSource` cannot send an Authorization header; the UI code needs no auth logic.
- builder's call: the owner asked for a pixel-art restyle of the office UI during V5. It runs as a sixth parallel stream (S6 UI) owning `src/aicorp/ui/` except `ui/dashboard/` (S3). Behaviour and the event-stream folding rules (`ui/state.js`) do not change.

## V5, Phase 2 (integration)

- builder's call: the sandbox user is fixed at `1000:1000`, matching the `sandbox` user in docker/Dockerfile. A custom seccomp profile must be an existing file; "unconfined" is refused. The runtime name is validated so it cannot smuggle extra docker flags.
- builder's call: `test_shell_output_and_events_are_redacted` builds its secret at runtime, because V5 policy refuses a tool call whose arguments contain a secret (that refusal is the intended behaviour).
- builder's call: `runtime.run_ops.end_run` calls `observability.tracing.on_run_end` (accepted CR), and `Settings.from_env` reads `AICORP_OTEL_EXPORTER` and `AICORP_SPEND_ALERT_FRACTION`. The OTLP exporter stays an optional manual install.
- builder's call: the CI eval gate compares a fake-LLM eval run against `evals/baseline.json` (33 tasks, written from a fake run). Rewrite it with `python -m aicorp.evals.gate --write-baseline` after an intended change in cost.


## V5, Phase 4 (review fixes)

- builder's call: `governed_call` reserves the worst case at the dearer of the agent's model and `settings.fallback_model`, and `FallbackLLM` runs the governance gate before the fallback attempt (wired by `build_services`). A pricier fallback can no longer overshoot the cap, and a kill between the two attempts stops the fallback.
- builder's call: runs started from the CLI or `aicorp serve` default to `AICORP_SANDBOX=auto` (Docker when the daemon answers). A run that falls back to the subprocess sandbox records `isolated: false` on `sandbox.started` and prints one warning that agent code runs on the host. The `Settings()` default stays `subprocess` for unit tests; CI pins it.
- builder's call: memo bodies that match the injection heuristics are wrapped as untrusted data and raise `security.flagged` (tool "memo"); benign memos stay plain, because memos are how agents assign work. Workspace file names shown to agents are neutralised.
- builder's call: untrusted-data block ids are a content hash, not random, so the LLM response cache can hit on repeated requests. Spoofing is stopped by neutralising look-alike delimiters.
- builder's call: `python -m aicorp.evals.gate --require-all` (used in CI) fails when a baseline task is missing from the run; subset smoke runs without the flag stay allowed.
- builder's call: a minimal committed ruff config (`E9`, `F`; F811 off in tests for pytest fixture imports) is the CI lint gate.

### Known V5 risks (from the review, not fixed)
- Subprocess mode is still not a security boundary; only Docker isolates agent code.
- The hash chain is unkeyed and its head is not anchored outside the store: anyone with write access to the database can rebuild the chain or truncate a run's tail without `aicorp audit` noticing.
- `aicorp resume` has no single-driver lock: resuming a run whose original process is still alive can double-reserve budget.
- A timed-out LLM request keeps running on a daemon thread; the provider may bill attempts the ledger does not record.
- Fake-LLM usage is constant per call, so the CI cost gate measures call counts, not prompt size. No type-check step and no Postgres service in CI yet (the Postgres parity tests skip).
- High-risk tool approvals come from config (`approved_risks` / env), not an interactive owner prompt.

## V6, Phase 0 (Lead)

- builder's call: three streams, as in A3. S1 Concurrency owns `runtime/queue.py`, `runtime/worker_cli.py` and their tests; S2 Economics owns `economics/` (forecast, routing, `forecast_cli.py`), `config.py` (routing file loading) and eval-side forecast measurement in `evals/`; S3 Memory and templates owns `roles/handbook.py`, `roles/template_cli.py`, the V6 part of `roles/templates_store.py`, `roles/ceo.py` (lessons in the plan prompt), `api/library.py`. The Lead owns `ui/` changes (forecast in the approval dialog, template library view) at integration, so no two streams edit the UI.
- builder's call: the Lead pre-wired the V6 hooks as pass-through: `ceo_plan` passes `handbook.lessons_for(...)` to the plan prompt as `template["handbook_lessons"]` and emits `org.forecast` from `economics.forecast.forecast_org` right after `org.proposed`; the approval interrupt carries `forecast`; `finish` calls `handbook.write_lessons`; CLI `submit | worker | jobs | routing | forecast | handbook | template-export | template-import` dispatch to stream modules; `/api/templates`, `/api/handbook`, `/api/runs/{id}/forecast` are 501 until S3 lands.
- builder's call: queue jobs carry their run id from submit time (a start job pre-assigns it), so job.* events sit on that run's log; template events use the pseudo-run id "templates".
- builder's call: a forecast never calls an LLM (deterministic, price table + history), and the handbook lessons are one gated, charged HR call at run end.

## V6 S2 (Economics)

- builder's call: the forecast (`economics/forecast.py`) prices the CEO, every proposed seat, the tester and HR at each role's model and the price table. Calls per seat come from past runs in the store that were approved and ended on their own (finished or failed; not killed, rejected or open; the 50 most recent), per role, preferring same-template runs, and only runs of the same model kind (scripted fake vs real: one says nothing about the other). A sub-hire's calls count toward the seat that hired it. Tokens per call: the role's history, else this run's own planning call(s), else 3000 in / 600 out. What the run already spent (the CEO's planning call) is counted at its ledger cost; only remaining calls are projected.
- builder's call: the band. With at least 3 seats of a role in history: expected = mean calls, low = p10 x 0.75, high = p90 x 1.25 (nearest-rank percentiles; the 25% margin covers token-size variance the call count does not see). Thinner history, or an unseen worker role (pooled worker history): mean x [0.5, 2]. No history: per-role defaults (ceo 5 [3..10], tester 3 [1..8], hr 2 [1..4], any seat 6 [2..15]). A seat that can hire adds max_children x a worker's high-end calls to the high end only. Everything is clipped to the company cap (spend can never exceed it) and the basis says so.
- builder's call: acceptance threshold. "A reasonable band" = actual spend inside [low_usd, high_usd] for at least 80% of eval tasks that have a forecast (`evals/forecast_check.MIN_HIT_RATE`). Why 80%: "most tasks" with room for the first runs of a new template (no or thin history) and for failure modes (tester retries, a stuck builder) that legitimately land outside; the band is about 0.5x..2x of expected with no history and about 0.75x..1.25x of the history spread once calibrated, which is tight enough to help the owner decide. Mean abs % error of the expected value is reported next to it, not gated.
- Measured: `tests/test_forecast_evals.py` runs 8 golden tasks (easy, medium and hard code tasks, two content tasks) with their fake LLMs: hit rate 8/8 (100%), mean abs % error 8.7% to 19% depending on how many runs fail on a loaded machine (failed runs cost more and still land inside the band). The fake LLM's usage is constant per call, so this measures call-count calibration, not prompt size; a real-model eval run reports its own hit rate in its dataset manifest.
- builder's call: the eval runner records forecast vs actual through its dataset export (`forecast.jsonl` and `manifest.json` "forecast": hit rate, mean abs % error); `python -m aicorp.evals.forecast_check [--eval-run ID]` prints it. `EvalResult` is frozen, so the forecast is read from the task run's org.forecast event rather than stored as new columns.
- builder's call: `aicorp forecast <run_id>` prints the run's org.forecast (or, for a run without one, computes it without emitting anything) and the actual spend (inside / outside the band once the run ended).
- builder's call: routing. A sample is one eval task run in which an agent of a role used a model; the run's pass/fail counts for every role in it (the eval set has no per-role grade). Per role: the cheapest model (lowest mean dollars that role spent per task run; ties by price table, then name) whose pass rate is within `--max-pass-drop` (default 5 points) of the best model seen for that role; one model seen: kept, and the reason says so. Fake-model results are ignored (writing "fake:scripted" into routing.json would break real runs). No minimum sample size: the table shows n per role.
- builder's call: `<home>/routing.json` is loaded by `Settings.from_env` into `role_models` before the env vars: `AICORP_MODEL_STRONG` still sets ceo and tester, and `AICORP_MODEL_CHEAP` ("everyone else") also drops routed non-ceo/tester roles. An unreadable file is ignored. `routing apply` is a state change, so it emits a `tool.call` (payload tool `routing_apply`, role_models, path) on the pseudo-run "routing" (no routing event type exists; change request filed); `show` and `suggest` only read.

## V6, Phase 4 (review fixes)

- builder's call: the forecast hit rate is over ALL eval tasks. A task with no forecast (forecaster failed, run never reached approval) counts as a miss, so a forecaster that fails on most tasks cannot pass the "reasonable band" check.
- builder's call: a worker that loses a job's lease is fenced: `aicorp worker` exits (code 75) rather than keep driving a run another worker may now own. Stopping one driver softly is not possible, because every halt path in the graph ends the run in the database. Its jobs resume from their checkpoints under other workers.
- builder's call: `AICORP_JOB_LEASE_S` is guarded (bad values fall back, anything under 5 s is raised to 5 s); an `approve` job with no answer never approves.
- builder's call: a rubric that came with a saved or imported template is shown to the CEO as untrusted data, like its seat prompts.
- builder's call: template files are size-checked by counting YAML aliases once (not expanded) before any recursive copy, so a small anchor bomb or a very deep file raises a template error instead of exhausting memory or recursing.
- builder's call: scratch directories for isolated test runs live under `<home>/tmp` (set by `build_services`); pytest on Windows lstat()s siblings of every ancestor of its target, so directories created and deleted in `%TEMP%` broke the tester of runs whose workspace was also under `%TEMP%`.

### Known V6 risks (from the review, not fixed)
- The forecast is calibrated on past runs, including eval runs; with the scripted fake model that is in-sample, so the measured hit rate shows the mechanism works but not accuracy on real models. A real-model eval run reports its own rate.
- The handbook's one HR call at run end is gated and charged but is not part of the forecast's HR estimate, so it adds a little spend outside the band (about 8% of a fake run).
- A queued start job cannot be killed before a worker claims it (its run row does not exist yet).
- `/api/handbook` returns every lesson without a limit, and the forecast reads recent run history on every approval.

## V7, Phase 0 (Lead)

V7 implements docs/sandbox-and-github.md (per-agent sandboxes and a GitHub repo per project) and a UI declutter (side menu, pixel-art polish).

- builder's call: three streams. S1 Sandbox owns `workspace/sandbox.py`, `tools/sandbox_tools.py`, `docker/`, the sandbox billing and `governance/policies.py` sandbox hooks, plus its tests. S2 Repo owns `repos/` (manager, local and GitHub backends), `tools/repo_tools.py`, the tester-verdict commit field and their tests. The Lead owns `ui/`.
- builder's call: both modules are OFF by default, so existing runs, prompts and evals see no change. `Settings.sandbox_tools`, `sandbox_per_agent`, `repo_backend` ("off" | "local" | "github") switch them on; `tools.base.extra_tools_for_role` adds the tools per role (sandbox_*: builder and fixer; repo_branch/commit_push/open_pr: builder and fixer only; repo_create and repo_merge: CEO). The least-privilege policy uses the same function, so a role can never use a V7 tool that is switched off.
- builder's call: `sandbox_for(services, run_id, owner)` gains an owner key (an agent id, or "tester"). With `sandbox_per_agent` off every owner shares the run's sandbox as before. `SandboxManager.destroy_owner` (HR on retire, via `HiringManager.on_retire`) and `destroy_all` (any run end, the kill switch included, via `run_ops.end_run`) are the destroy paths.
- builder's call: `services.repos` (a `RepoManager`) is the only holder of the GitHub token. It runs git and HTTP on the host, so code runs only in the sandbox and only commits leave it. `end_run` calls `repos.revoke_run`, which is how the kill switch revokes the token.
- builder's call: `repo_merge` is allowed only when the latest `test.verdict` of the run passed and its commit is the PR head (the tester approved exactly what is merged).
- builder's call: sandbox runtime is billed to the agent at `sandbox_usd_per_second` for Docker sandboxes only (the dev subprocess fallback is free), so fake-LLM runs and the eval baseline are unchanged.

## V7 S1 Sandbox (Sandbox engineer)

- builder's call: `SandboxManager.for_owner(run, root, owner)` keeps one sandbox per (run, owner) only when `sandbox_per_agent` is on (docker container `aicorp-<run>-<owner>`; subprocess fallback: a private scratch dir under `<home>/tmp`, removed on destroy). With it off every owner (the tester too) shares the run's single sandbox, byte-for-byte as before; the tester is guaranteed separate only when per-agent mode is on. `shell.py` and `tester.py` pass the caller / "tester" as owner. `SandboxManager.close(run)` (called by the tester before its checks) now stops the shared sandbox and every agent sandbox except the tester's.
- builder's call: limits are the settings ceilings (`sandbox_cpus`, `sandbox_memory`, `sandbox_wall_s`, `sandbox_disk_mb`); `sandbox_create(limits)` can only lower them. The scratch disk is a size-limited tmpfs at /scratch (docker only; owner sandboxes only, so shared-sandbox argv is unchanged). The wall cap applies to per-agent sandboxes and to the sandbox_* tools, not to the shared run sandbox (its callers already pass their own timeouts). A timeout, a SIGKILL exit 137 (read as the memory cgroup) or "No space left on device" emits `sandbox.limit_hit {limit: time|memory|disk|budget, agent}` and the output says so; a budget refusal reports limit "budget".
- builder's call: billing is a `MeteredSandbox` wrapper that `for_owner` puts around docker sandboxes only. Before each command it caps the timeout at floor(min(agent remaining, company remaining, minus open reservations) / usd_per_second), reserves that amount with the ledger (V1-V5 reservation rules), runs, then `BudgetLedger.charge_sandbox` bills the elapsed seconds (clamped to the hold, so the cap cannot be exceeded) as a `budget.charged` entry (model "sandbox", zero tokens) plus `sandbox.charged`. A command with less than 1 second of budget left is refused (exit 125). The subprocess sandbox is free, so fake-LLM spend and the eval baseline do not change. Spend flows through the ledger, so the 80% hiring freeze and the payroll report include it (tested). The tester is billed to the tester agent.
- builder's call: network is `--network none` unless `sandbox_network_allow` is non-empty. Then `workspace/egress.py` (pure-Python allowlisting HTTP and CONNECT proxy; exact hosts and subdomains, raw IPs and non-80/443 ports denied unless listed as `host:port`, names resolving to private addresses denied, every denial logged) is started lazily on 0.0.0.0, and docker sandboxes join the internal network `aicorp-egress` (created with `docker network create --internal`) with `HTTP(S)_PROXY=http://host.docker.internal:<port>` and `--add-host host.docker.internal:host-gateway`. The network name is read with `getattr(settings, "sandbox_network_name", "aicorp-egress")` (no such setting exists yet; see change-requests.md).
- UNVERIFIED: the docker network wiring (internal network, host-gateway reachability of a host-bound proxy, the tmpfs scratch flags, OOM exit-code detection) is covered only by argv unit tests, not run against a Docker daemon (none is running on the dev machine). The proxy logic itself is tested with real sockets on localhost. On Docker Desktop an `--internal` network may not reach the host gateway; if so, run the proxy in a sidecar container on that network instead.
- builder's call: no secrets inside: the container environment is `CONTAINER_ENV` plus proxy variables, the subprocess environment is `shell_env()` (allowlist); a test plants API keys, a GitHub token and AICORP_* values and checks none are visible inside a sandbox.
- builder's call: destroy paths all end in `SandboxManager`: `sandbox_destroy` (own sandbox only), `destroy_owner` (via `HiringManager.on_retire`, which every retirement path uses: HR's idle policy, `request_retire`, direct `retire`), `destroy_all` (run end and kill switch, via `run_ops.end_run`). Each emits `sandbox.destroyed {owner, kind, reason}` per sandbox. Sandboxes are created lazily on first use (`sandbox.started` carries the owner) or by `sandbox_create`; hire-time creation would need an edit in `hiring.py`, outside S1's paths, and lazy creation costs nothing for agents that never run code.
- builder's call: a caller may only touch its own sandbox (`agent_id` empty, or its own id/name; anything else is a ToolDenied). Paths are workspace-relative (no `..`, no absolute, no `.git`) or `/scratch/...`; workspace paths are read and written on the host through the Workspace (the mounted folder is what teams share), /scratch through the sandbox. In the subprocess fallback /scratch is a host dir reachable only through sandbox_read/sandbox_write, not from commands.

## V7 S2 Repo (Repo engineer)

- builder's call: `RepoManager` (`repos/manager.py`) is the only holder of the GitHub token and the only caller of a backend. Roles: only the CEO creates a repo and merges; only builder and fixer create branches, push and open PRs. One repo per project (a second `repo_create` is denied; a name collision gets a suffix). Branch names are validated, `main` is protected (no direct push), and a push needs a prior `repo_branch` event.
- builder's call: merge gate. `merge_pr` is refused unless the LATEST `test.verdict` of the run has `passed` and its `commit` equals the PR head. The PR head is re-read from the backend at merge time, so a push after the verdict makes the approval stale. `Verdict` gained optional `commit` and `branch`, recorded by the tester from the workspace HEAD when it emits the verdict.
- builder's call: limits are per run and counted from `repo.pushed` events (the hourly window from event timestamps), so they survive restarts and cannot be reset by an agent. Every refusal emits `repo.denied`.
- builder's call: two backends. "local" keeps bare repos under `<home>/repos` and a JSON pull-request table (no network; used by every automated test). "github" uses the REST API and `git push` over HTTPS from the host; the token reaches `git` only through `GIT_CONFIG_COUNT` / `http.extraHeader` in that one subprocess's environment (never argv or the URL) and is scrubbed from every error. `revoke()` clears the token and calls `DELETE /installation/token` only for GitHub App tokens (`ghs_`); a PAT cannot revoke itself, so after a run it is simply no longer used.
- builder's call: `repo_commit_push` treats the shared workspace as the truth: it points HEAD at the feature branch without touching files, so the commit is a snapshot of the work tree. The tester's recorded commit is the workspace HEAD at verdict time; the runtime's auto-commit can put HEAD ahead of the pushed commit, in which case the merge is denied until the next `repo_commit_push` (fail closed).
- UNVERIFIED against real GitHub: the REST endpoints and payloads (written from the API's documented shape and tested against a fake HTTP layer), the `http.extraHeader` Basic auth with `x-access-token` in a real `git push`, merging pinned to the head sha, and `DELETE /installation/token`. No real repo was created and none will be until the owner sets `AICORP_REPO_BACKEND=github` with their own token.

## V7 UI (Lead)

- builder's call: the office has an icon rail on the left and one slide-out drawer (Team, Activity, Meeting, Org, Costs, Memos, Verdict) instead of three fixed columns; the floor keeps the full width. Every element id and render function was kept, so the event-stream folding and replay are unchanged. The open panel lives in the URL hash (`#costs`) and Esc closes it.
- builder's call: the rail carries live badges (agents, memos, a flashing "!" when a meeting seat waits for the owner, a spend warning from 80% of the cap, a pass/fail mark for the verdict), so nothing needs to stay open to be noticed. A meeting seat still opens its panel by itself.
- builder's call: pixel polish is cosmetic only: a break room, envelopes that fly between desks for each new memo (live runs, off under reduced motion), bubbles kept inside their rooms, pulsing "working" chips.

### V7 S1 review fixes (Sandbox engineer)

- builder's call (supersedes "with per-agent off the tester shares the run sandbox" above): `for_owner("tester")` ALWAYS returns the tester's own sandbox, per-agent mode or not (docker: container `aicorp-<run>-tester`; subprocess: its own `SubprocessSandbox`). The team keeps the shared run sandbox when per-agent is off. The tester's own sandbox has no wall cap (its callers set their timeouts); the tester still stops the team's sandboxes before its checks, and its one-shot hidden-test containers are unchanged.
- builder's call: egress proxy hardening. A random per-manager credential (`Proxy-Authorization: Basic`, embedded in the HTTP(S)_PROXY URL given to containers) is required; anything else gets 407 and is logged. The proxy binds to the egress network's gateway address when `docker network inspect` yields one, else to loopback only (containers then reach it as host.docker.internal, which works on Docker Desktop). The network is created `--internal` with `com.docker.network.bridge.enable_icc=false`, so containers cannot reach each other. The credential is visible inside the sandbox by design (it only authorises the allowlisting proxy). Plain-HTTP forwarding rewrites Host to the URL's authority; HTTPS tunnels are opaque, so only host and port are checked there.
- builder's call: billing covers CONTAINER LIFETIME for owner containers (per-agent mode and the tester's own): the time since the last billing point is charged at every command start and finish, scratch read/write and destroy, and the container start is billed from creation. Charges are clamped to what the agent and company can still afford; when that is exhausted the container is destroyed (its background processes die) and the command is refused, so the hard cap holds. Reservation and timeout capping are unchanged. The shared run container (per-agent off) has no single owner, so there each command's own duration is billed to its caller; background processes in the shared container are not attributed. A killed (timed-out) run container is treated as down until the next command. Subprocess stays free.
- builder's call: the disk limit also covers the project workspace: after each command of a per-agent (or tester) sandbox the workspace size is measured against the new `sandbox_workspace_mb` (default 2048); over it, `sandbox.limit_hit` (limit "disk", scope "workspace") is emitted and further commands are refused until it is under the limit again. Commands that only delete (rm, rmdir, git clean) are still allowed, otherwise the agent could never recover.
- builder's call: every container is labelled `aicorp.run`, `aicorp.owner`, `aicorp.home`; `SandboxManager.gc_orphans()` removes labelled containers of this home whose run is terminal or unknown to the store (docker only; no-op without a daemon). It also runs once, lazily, when the manager first creates a container; calling it at `aicorp worker` / `aicorp serve` start needs cli/worker_cli (change request). `DockerSandbox.close` (and so `destroy_all`) also removes in-flight one-shot containers.
- UNVERIFIED without a Docker daemon: the network create/inspect commands and that `--internal` + icc=false still lets containers reach the proxy on the gateway address (Docker Desktop may not expose the gateway; the loopback fallback is used then), host.docker.internal resolution, label filtering in `docker ps`, one-shot removal, and OOM exit-code detection. All are covered only by argv / fake-subprocess unit tests; the proxy auth, Host rewrite, billing and workspace guard are tested for real.

## Desktop app (launcher and office UI)

- builder's call: Cargo forbids a space in a binary name, so the launcher builds as `ai-corp.exe`; `packaging/build.ps1` copies it into the install as `AI Corp.exe`.
- builder's call: the office asks `/api/health` once at load whether it is in the desktop app and keeps the answer in a plain variable, so ChatGPT sign-in can still open its browser tab synchronously inside the click (an `await` first would get the tab blocked as a pop-up in a browser).
- builder's call: the "connect first" notice for the lobby already existed in the prompt bar (`pb-note`, with Start disabled), so no second notice was added.
- builder's call: an interrupted run's chip reuses the owner-blue "needs you" style of `awaiting_approval`; no new colours.
- builder's call: `src/aicorp/__main__.py` added. The launcher runs `python -m aicorp serve`, which failed with "No module named aicorp.__main__" on the first manual check; only the `aicorp` console script existed.
- builder's call: the launcher talks to the local server over a hand-written HTTP/1.0 GET on `std::net::TcpStream` (health and `/api/runs`); `ureq` is not used. It pins the `windows` crate to 0.62, the version wry 0.58 already pulls in, so there is one copy.
- builder's call: the second instance finds the first window by its title "AI Corp" (tao's window class is the generic "Window Class") and keeps looking for up to 10 s, so a double-click while the first is still starting focuses it once its window exists.
- builder's call: only http(s) and mailto URLs are handed to ShellExecute; file:, shell and app-protocol links from the page are dropped.
- builder's call: the app icon is an original 16x16 pixel building in the office palette, drawn by `packaging/launcher/icon/make_icon.py` (stdlib only) into `app.ico` (16/32/48/256 PNG) and embedded as resource 1 by `build.rs` (embed-resource).
- builder's call: the installer pins python-build-standalone CPython 3.13.18 (20261201) and MinGit 2.56.1.2 with the SHA-256 digests GitHub publishes for those assets; the build re-checks each download and deletes it on a mismatch.
- builder's call: package `tests` folders inside site-packages are not stripped from the bundle (the spec allowed it "where safe"); only `__pycache__` and `*.pyc` are. lzma2 packs the 388 MB install into a 76 MB installer.
- builder's call: keyring's Windows backend stores an entry under the target `<service>` or, when that is taken, `<user>@<service>` (keyring 25.7 `WinVaultKeyring._compound_name`). The uninstaller's opt-in clean-up deletes targets equal to `aicorp-desktop` or ending in `@aicorp-desktop`, nothing else.
- builder's call: the uninstaller asks "Also delete my projects and history" after Inno's own "Are you sure?" (at `usUninstall`), with a single Continue button; closing that box keeps the data. Silent uninstalls never delete data.
- builder's call: the installer replaces `{app}\runtime` wholesale on upgrade (`[InstallDelete]`) so packages dropped from the lock cannot linger.
- owner's decision (2026-12-04): there is no budget on a plan. Calls on the owner's Claude plan (`claude-plan:`) or ChatGPT plan (`chatgpt:`) cost $0 in the ledger, so plan seats never run out and never trip the company cap; seats on API models (per-token billing) keep their budgets and the cap, also in a mixed run. The plan test and the forecast still show the API-equivalent price. Found in the desktop acceptance run: a CEO on Opus ran out of its $0.30 seat budget (15% of the $2 default cap) after two meetings and the finished run stalled.
- builder's call: in desktop mode the default seats are the `claude-plan:` versions of the default models (the Connect panel offers no Console API models); saved choices and `AICORP_MODEL_*` still win.

## Software factory (2026-12-06, docs/software-factory.md)

- owner's decisions (2026-12-06): factory ceremony scales with job size (small runs stay one builder); no Codex workers for now; Redis + Postgres and a cloud mode go in a separate plan (docs/superpowers/plans/2026-12-06-cloud-stack.md).
- builder's call: a factory run keeps WorkMode project/one_shot; `run.factory` (written once by ceo_plan) is the switch every later step reads.
- builder's call: the CEO exists before the factory decision, so `store.set_agent_tools` (event `agent.tools_set`) swaps its tools (no `declare_done`; `answer_question` added). The board decides when the run is done.
- builder's call: worktrees live under `<home>/worktrees/<run>/<task>`, never next to the project folder (which may be the owner's own). A fresh repo still on `master` is renamed to `main` for factory runs.
- builder's call: a task starts only once its acceptance tests exist. Found by the end-to-end demo: the tester's prepare and the builder's first turn ran in the same superstep, so a fast builder could hand over a commit without the visible tests.
- builder's call: per-task acceptance test files carry the task id (`test_acceptance_t2_*.py`). Found by the end-to-end demo: once merged, same-named files in different task folders made pytest refuse to collect ("import file mismatch").
- builder's call: a factory run's final check accepts the per-task suites instead of a run-level suite (each task passed its own before merging; the visible ones run again with the team's tests on main).
- builder's call: reviews use the tool name `submit_code_review` (the tester owns `submit_review`); a review that cannot run counts as approved and is marked skipped, because the task already passed its tests.
- builder's call: on GitHub, the factory pushes the task branch, opens the PR, merges locally and pushes `main`; GitHub then shows the PR merged. No GitHub merge call, and nothing is pushed if the merged tree has secret-looking content.
- builder's call: owner merge approval is answered through the existing review endpoint (`action: merge`) at any time; the run only pauses at a `merge_approval` checkpoint when nothing else can move.
- builder's call: the owner level of an escalation is an `alert.raised` (kind `task_escalated`), not a `human.interrupt`: an unanswered interrupt makes the run look parked on the owner while the team keeps working.
- builder's call: the turn cap counts `agent_turn` spans, not LLM calls (a turn's tool loop makes many calls). Found by the end-to-end demo: a builder that fixed one review comment was escalated after one turn.
- builder's call: builder lessons come from the same handbook call as the CEO's (`builder_lessons` key, factory runs only), stored with `audience: builder`; CEO lesson payloads are unchanged.
- builder's call: the Factory panel reads `GET /api/runs/{id}/factory` (debounced 1.5 s) rather than folding every factory event in the browser; the Tasks badge and mirror live in ui/workmode.js.

## Cloud stack (2026-12-06; removed 2026-12-08, see the end of this file)

- owner's decisions (2026-12-06): add Redis + Postgres; build cloud now as code run locally with docker compose (no hosting); no cloud LLM runs until the owner adds a Console API key with credit; the Claude plan login is never used in cloud mode.
- builder's call: Postgres is the only source of truth. Redis carries "run R has events up to seq N", a kill-switch mirror and worker wake-up tokens; streams re-read the event log by seq after every wake-up, so Redis can lose, delay or repeat messages without a gap or duplicate, and everything falls back to polling when it is down.
- builder's call: `QueueRunController` subclasses the thread controller and only swaps how an action runs (a queue job instead of a thread), so cloud and desktop share every state check. The queue gained `review` and `resume` jobs so the cloud UI can answer every prompt the desktop UI can.
- builder's call: the API-key check applies when a seat or the fallback uses an `anthropic:` model; an all-OpenAI setup is not blocked by a missing Anthropic key.
- builder's call: the API and the workers share one `/data` volume: a worker that re-claims a run needs the dead worker's workspace, task worktrees and git dirs.
- builder's call: cloud runs never use a folder on the owner's computer (HTTP 400; the page hides the folder picker).

## Desktop app only (2026-12-08)

- owner's decision (2026-12-08): no website, only the desktop app. The cloud stack above is removed (cloud mode, Redis live layer, docker compose stack, docs/cloud.md). The office page stays: the desktop window shows it. The local job queue, `aicorp worker` and the optional Postgres store stay; they predate the cloud stack.
