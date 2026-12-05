# Cloud Stack (Redis + Postgres + docker compose) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** AI Corp runs as a cloud-shaped stack on one machine with `docker compose up`: API server, Postgres (durable history), Redis (live state and messaging) and worker containers that keep running projects while the browser is closed.

**Architecture:** Postgres storage (`bus/store_pg.py`), Postgres checkpoints, the durable job queue (`runtime/queue.py`) and worker processes (`runtime/worker_cli.py`) already exist. This plan adds a Redis layer (event fan-out to SSE streams, kill-switch flag, worker wake-ups), a `cloud` server mode in which the API submits jobs to the queue instead of running graphs in its own threads, container images and a compose file. Cloud runs use API-key models only; the Claude plan login is refused there.

**Tech Stack:** Python 3.13, FastAPI, psycopg 3, `redis` (redis-py ≥ 5, new optional extra `cloud`), Docker, docker compose v2.

**Spec:** `docs/software-factory-features.md` §13 (Redis for live state and messaging, Postgres for durable history, resume after crash) and §14 (cloud mode keeps working while the user is offline). Owner decisions (2026-12-06): add Redis + Postgres; build cloud now as "just the code" run locally with docker compose; no cloud LLM runs until the owner adds a Console API key with credit; the Claude plan must not be used in cloud.

## Global Constraints

- Desktop and `aicorp serve` without the new settings behave exactly as today (SQLite, in-process runs, no Redis).
- Redis is optional and never the source of truth: every Redis message is derived from a Postgres/SQLite event; if Redis is down the server falls back to polling the event log.
- `redis` is an optional extra (`uv sync --extra cloud`); importing aicorp without it must work.
- Cloud mode (`AICORP_MODE=cloud`) requires `AICORP_DATABASE_URL` (postgresql://) and `AICORP_API_TOKEN`; the server refuses to start otherwise with a one-line reason.
- Cloud mode refuses `claude-plan:` and `chatgpt:` models: a run start with such a model gets HTTP 400 `"the Claude plan and ChatGPT plan logins work only in the desktop app; cloud runs need an API key model"`.
- Without `ANTHROPIC_API_KEY` a cloud run start gets HTTP 400 `"cloud runs need an Anthropic API key: set ANTHROPIC_API_KEY in .env"`; the fake model (`AICORP_FAKE=1`) is allowed for the demo.
- Secrets only through `.env` (gitignored); `.env.example` committed with empty values.

## Review Focus

1. Redis restarts mid-run: open SSE streams must keep delivering events (fallback to polling, no duplicates, no gaps by `seq`). (Task 1 test `test_stream_survives_redis_drop`.)
2. A worker container killed mid-run: another worker must resume the run from its checkpoint after the lease (`lease_s`), and the UI shows it continuing. (Task 3 compose test `test_worker_kill_resumes`.)
3. Kill switch pressed in the UI while a worker in another container runs the graph: the worker must stop within one superstep. (Task 1 test `test_killswitch_crosses_processes`.)
4. Two API replicas: a run start must create exactly one job. (Task 2 test `test_start_is_idempotent_per_request_id`.)
5. Compose started without `.env`: services start and the UI explains what is missing rather than crashing. (Task 3 check.)

---

### Task 1: Redis live layer

**Files:**
- Create: `src/aicorp/bus/live.py`
- Modify: `pyproject.toml` (extra `cloud = ["redis>=5"]`), `src/aicorp/config.py` (`redis_url: str | None`, env `AICORP_REDIS_URL`), `src/aicorp/bus/event_log.py` (publish after append), `src/aicorp/api/app.py` (`event_stream`), `src/aicorp/governance/killswitch.py`, `src/aicorp/runtime/worker_cli.py` (wake-up)
- Test: `tests/test_live_redis.py` (uses `fakeredis` as a dev dependency; tests skip if it is missing)

**Interfaces:**
- Produces:
  - `live.open_live(settings) -> Live`: `RedisLive` when `redis_url` is set and `redis` imports, else `NullLive`.
  - `Live.publish(run_id: str, seq: int) -> None` — channel `aicorp:run:<run_id>`, message = seq (events are read from the store; Redis carries only "something new up to seq").
  - `Live.wait(run_id: str, after_seq: int, timeout_s: float) -> bool` — True when a newer seq was published.
  - `Live.set_flag(key: str, value: str) / get_flag(key) -> str | None` — kill switch mirror `aicorp:kill:<run_id>`.
  - `Live.notify_job() / wait_job(timeout_s) -> bool` — list `aicorp:jobs` wake-up for workers.
  - All Redis errors are caught and logged once per minute; callers then behave as with `NullLive`.
  - `EventLog.append` calls `live.publish(run_id, seq)` after commit. `event_stream` waits on `live.wait` instead of `asyncio.sleep(poll_interval_s)` (still re-reads the store by `after_seq`, so it can't skip or duplicate). The kill switch writes the flag and the event; `is_engaged` checks the flag first, then the event log.

- [ ] **Step 1: Failing tests**: `test_publish_wakes_stream`, `test_stream_survives_redis_drop` (fakeredis raises ConnectionError mid-stream; events by seq still arrive once each), `test_killswitch_crosses_processes` (two Services on one fakeredis + one SQLite file), `test_no_redis_installed_uses_null_live`.
- [ ] **Step 2: Run** `uv run pytest tests/test_live_redis.py -q` → FAIL. **Step 3: Implement.** **Step 4:** PASS, plus `tests/test_api.py tests/test_governance.py tests/test_worker.py`.
- [ ] **Step 5: Commit** `"Cloud: Redis live layer for event streams, kill switch and worker wake-ups"`

### Task 2: Cloud server mode

**Files:**
- Create: `src/aicorp/api/queue_runner.py`
- Modify: `src/aicorp/config.py` (`mode: Literal["desktop","cloud"] = "desktop"`, env `AICORP_MODE`), `src/aicorp/api/server.py`, `src/aicorp/api/app.py` (`/api/health` gains `mode`, `workers`), `src/aicorp/ui/app.js` (cloud banner)
- Test: `tests/test_cloud_mode.py`

**Interfaces:**
- Consumes: `runtime.queue.open_queue(settings) -> JobQueue`, `Job`, `Live.notify_job`.
- Produces:
  - `QueueRunController` implementing the existing `RunController` protocol (`api/contracts.py`): `start`, `approve`, `answer`, `message` submit jobs (`aicorp.runtime.queue.Job`) with the run id chosen in the API; `busy(run_id)` = a job of the run is queued or claimed. Each start request carries `request_id` (UUID from the UI; generated when missing); a second submit with the same `request_id` returns the existing run (unique index on `jobs.request_id`).
  - `server.create_app` picks `QueueRunController` when `settings.mode == "cloud"` and validates the Global Constraints (database URL, API token) at start.
  - Model checks at run start in cloud mode (exact messages in Global Constraints).
  - `/api/health` → `{"mode": "cloud", "workers": n}` (workers seen heartbeating in the last 60 s, from `jobs`/worker heartbeat rows).
  - UI: in cloud mode a one-line banner "Cloud mode: projects keep running on the workers when you close this page." and, when no API key is configured, "Cloud runs need an Anthropic API key (ANTHROPIC_API_KEY in .env)."

- [ ] **Step 1: Failing tests**: `test_cloud_start_submits_job_not_thread`, `test_cloud_refuses_plan_models`, `test_cloud_requires_postgres_and_token`, `test_start_is_idempotent_per_request_id`, `test_desktop_mode_unchanged`.
- [ ] **Step 2–4:** FAIL → implement → PASS with `tests/test_api.py tests/test_queue.py tests/test_concurrency.py`.
- [ ] **Step 5: Commit** `"Cloud: server mode that hands runs to the worker queue"`

### Task 3: Images and docker compose

**Files:**
- Create: `Dockerfile`, `docker/compose.yaml`, `docker/.env.example`, `docker/README.md`, `tests/e2e/test_compose.py` (marked `compose`, skipped unless `AICORP_COMPOSE_TESTS=1`)
- Modify: `.gitignore` (`docker/.env`), `.dockerignore`, `pyproject.toml` (pytest marker `compose`)

**Interfaces:**
- `Dockerfile`: `python:3.13-slim`, installs `git` and `uv`, `uv sync --frozen --extra cloud --no-dev`, non-root user `aicorp`, `ENTRYPOINT ["uv","run","--no-sync","aicorp"]`. Home `/data` (volume).
- `docker/compose.yaml` services:
  - `postgres` (postgres:17, volume `pgdata`, healthcheck `pg_isready`)
  - `redis` (redis:7-alpine, `--appendonly yes`, volume `redisdata`)
  - `api` (image built from `Dockerfile`, command `serve --host 0.0.0.0 --port 8765`, env `AICORP_MODE=cloud`, `AICORP_DATABASE_URL=postgresql://aicorp:${POSTGRES_PASSWORD}@postgres/aicorp`, `AICORP_REDIS_URL=redis://redis:6379/0`, `AICORP_API_TOKEN`, `ANTHROPIC_API_KEY`, `AICORP_FAKE`; port `127.0.0.1:8765:8765`; depends_on healthy postgres/redis)
  - `worker` (same image, command `worker`, same env, `deploy.replicas: 2`, volume `workspaces:/data/workspaces`, `mem_limit: 2g`, `pids_limit: 512`)
  - Volumes: `pgdata`, `redisdata`, `workspaces`.
- `.env.example`: `POSTGRES_PASSWORD=`, `AICORP_API_TOKEN=`, `ANTHROPIC_API_KEY=`, `AICORP_FAKE=1`.
- `docker/README.md`: start (`cd docker && cp .env.example .env && docker compose up -d --build`), open `http://127.0.0.1:8765/?token=<AICORP_API_TOKEN>`, scale workers, stop, where data lives, and that real cloud runs need `ANTHROPIC_API_KEY` with credit; the Claude plan login is desktop-only.

- [ ] **Step 1: Write `tests/e2e/test_compose.py`**: `test_compose_fake_run_finishes` (compose up with `AICORP_FAKE=1`; start a run via the API with the token; it reaches `finished`), `test_worker_kill_resumes` (`docker compose kill worker` mid-run, `up -d worker`; the run still finishes), `test_ui_explains_missing_key` (`AICORP_FAKE=0`, no key: start returns the 400 message).
- [ ] **Step 2: Build and run** `AICORP_COMPOSE_TESTS=1 uv run pytest tests/e2e/test_compose.py -q` → FAIL until the files exist; then PASS. (Docker Desktop is installed on the owner's PC.)
- [ ] **Step 3: Commit** `"Cloud: Dockerfile and docker compose stack (api, workers, Postgres, Redis)"`

### Task 4: Docs and full suite

- [ ] **Step 1:** `docs/cloud.md`: architecture (who writes what where), settings, the Redis channels and keys, failure behaviour (Redis down, worker killed, Postgres down), the API-key rule, what is not built (hosted deploy, per-worker sandbox containers per task, desktop app as cloud client). Link it from `README.md`; `CHANGELOG.md`; `docs/decisions.md` (Redis is a cache/fan-out only; Postgres is the source of truth).
- [ ] **Step 2:** `uv run pytest -q -p no:cacheprovider` (background) and `node --test tests/ui/*.test.mjs` → pass.
- [ ] **Step 3: Commit** `"Cloud stack: docs"`
