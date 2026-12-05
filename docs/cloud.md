# Cloud stack

AI Corp can run as a cloud-shaped stack: an API server, worker processes, Postgres and
Redis. Projects keep running on the workers while the browser is closed, a crashed worker's
run is picked up by another one, and API servers and workers can be added or restarted at
will. Today the stack runs on one machine with docker compose ([docker/README.md](../docker/README.md));
nothing is hosted.

Plan: `docs/superpowers/plans/2026-12-06-cloud-stack.md`. Spec: `docs/software-factory-features.md`
§13 (Redis for live state and messaging, Postgres for durable history, resume after a
crash) and §14 (cloud mode keeps working while the user is offline).

## Who writes what where

```
browser ── HTTP / SSE ──> api (aicorp serve, AICORP_MODE=cloud)
                            │  reads: runs, events, memos, task board   ── Postgres
                            │  writes: jobs (start, approve, say, review, resume), kill flag
                            │  wakes workers / waits for new events     ── Redis
                            v
                          worker x N (aicorp worker)
                            │  claims a job (lease), runs the run's graph, heartbeats
                            │  events, checkpoints, ledger, memos       ── Postgres
                            │  publishes "run R has events up to seq N" ── Redis
                            v
                          /data volume: workspaces, task worktrees, settings files
```

| Store | Holds | Source of truth? |
|---|---|---|
| Postgres | runs, the event log (hash-chained), agents, memos, the budget ledger, `jobs`, `workers`, LangGraph checkpoints | yes |
| Redis | wake-ups and a kill-switch mirror | no: every Redis message is derived from a Postgres event |
| `/data` | project files, git worktrees and git dirs of factory tasks, `models.json` and other settings files | yes, for files |

## Settings

| Env | Setting | Meaning |
|---|---|---|
| `AICORP_MODE=cloud` | `mode` | the API queues every run action; default `desktop` (runs in the server's threads) |
| `AICORP_DATABASE_URL` | `database_url` | `postgresql://...`; required in cloud mode |
| `AICORP_API_TOKEN` | `api_token` | bearer token for the UI and API; required in cloud mode |
| `AICORP_REDIS_URL` | `redis_url` | `redis://...`; optional (without it streams and workers poll) |
| `AICORP_FAKE=1` | | `serve` and `worker` use the scripted demo company (same as `--fake`) |
| `AICORP_JOB_LEASE_S` | | how long a claimed job survives without a heartbeat (compose: 60) |
| `ANTHROPIC_API_KEY` | | the Console API key real cloud runs use |

`redis` is the optional extra `cloud` (`uv sync --extra cloud`); without the package, or
without `AICORP_REDIS_URL`, AI Corp runs exactly as before.

`aicorp serve` in cloud mode refuses to start without Postgres or the token, with one line
saying which (`aicorp serve: cloud mode needs Postgres: set AICORP_DATABASE_URL ...`).

## The API in cloud mode

`api/queue_runner.py` `QueueRunController` replaces the thread controller. It keeps the
same checks (a run must be awaiting approval to approve, and so on) but never runs a graph:

- `POST /api/runs` queues a `start` job with a run id chosen by the API and returns it once
  a worker has created the run (or after 5 s). The body's `request_id` (the UI sends a new
  UUID per click) makes the start idempotent: the same id twice, on any API replica,
  returns the first run (unique index on `jobs.request_id`).
- approve, say, review (version, tasks and merge answers) and resume queue `approve`,
  `say`, `review` and `resume` jobs. A run's jobs run one at a time, in order.
- A message to the CEO and a merge decision while the team works are written straight to
  the database; the worker driving the run reads them.
- kill engages the kill switch in Postgres and Redis; the worker running the graph stops at
  its next gate check (within one superstep).
- `busy` = a job of the run is queued or claimed with a live lease.
- `GET /api/health` adds `mode`, `workers` (workers seen in the last 60 s, from the
  `workers` table each worker updates every 15 s) and `api_key`.

The page shows "Cloud mode: projects keep running on the workers when you close this
page.", plus a line when no API key is set and one when no worker is running. In cloud
mode it does not offer a folder on your computer: projects live in the workers' volume.

## Models: API keys only

The Claude plan and ChatGPT plan logins are personal and work only in the desktop app
(Anthropic's and OpenAI's terms). In cloud mode:

- a run start with any seat (or the fallback model) on `claude-plan:` or `chatgpt:` gets
  HTTP 400: "the Claude plan and ChatGPT plan logins work only in the desktop app; cloud
  runs need an API key model";
- with an `anthropic:` model and no `ANTHROPIC_API_KEY`: HTTP 400 "cloud runs need an
  Anthropic API key: set ANTHROPIC_API_KEY in .env";
- the account panel refuses to save a plan model in cloud mode (same message);
- workers read the saved model choices (`/data/models.json`) for every job, so a change
  made in the UI applies to the next job without a restart; a job with a plan seat fails
  with the first message, and a worker started with plan seats keeps running (it warns
  and fails only those jobs) rather than crash-looping;
- the fake model (`AICORP_FAKE=1`) needs no key, for the demo.

No real cloud run happens until the owner adds a Console API key with credit.

## Redis channels and keys (`bus/live.py`)

| Name | Kind | Written by | Read by |
|---|---|---|---|
| `aicorp:run:<run_id>` | pub/sub, message = seq | every event append (after its insert) | SSE streams of that run |
| `aicorp:kill:<run_id>` | key, `"1"` | the kill switch | `is_engaged` before the database |
| `aicorp:jobs` | list of wake-up tokens (capped at 100) | job submit (API, `aicorp submit`) | idle workers (`BLPOP`) |

Streams never trust the message: a wake-up only tells the stream to re-read the event log
after the last seq it sent, so a lost, late or repeated message can neither skip nor
repeat an event. One pub/sub listener thread per process keeps the latest seq per run in
memory; an open SSE stream checks it every 50 ms and costs no thread. Without Redis the
stream polls every 0.25 s; with Redis the poll only backs up a lost message (every 2 s).

## Failure behaviour

| Failure | What happens |
|---|---|
| Redis down or restarted | Every Redis call is caught; the warning is logged at most once a minute and Redis is left alone for 5 s after an error. Streams fall back to polling (no gaps or duplicates: they read by seq), the kill switch reads Postgres, workers poll the queue every second. Recovers by itself. |
| A worker killed mid-run | Its job stays claimed until the lease runs out (`AICORP_JOB_LEASE_S`); another worker re-claims it and continues the run from its last checkpoint (`run.resumed`, worker id in the payload). A run that died before its first checkpoint ends as failed (`worker_lost_before_checkpoint`). |
| A worker that lost its lease (stalled) | It exits (code 75) so two workers never drive one run; compose restarts it. |
| The API restarted | Nothing is lost: runs live in Postgres and on the workers. Open pages reconnect their streams (`Last-Event-ID`). |
| Postgres down | API requests and workers fail until it is back; jobs and runs resume from Postgres afterwards. There is no second database. |
| Compose without `docker/.env` | `docker compose up` stops before starting anything and names `POSTGRES_PASSWORD` or `AICORP_API_TOKEN`. Without `ANTHROPIC_API_KEY` everything starts and the page explains why real runs are refused. |

## Not built

- **Hosted deploy**: no cloud provider, domain, TLS or account system; the stack listens on
  `127.0.0.1` only.
- **A sandbox container per task**: agents run inside the worker container (which keeps
  them off the host), not in a container per task or per agent; the Docker sandbox was
  removed on 2026-12-03 and stays removed.
- **The desktop app as a cloud client**: the desktop app still runs its own local server;
  it cannot yet point at a cloud API.
- **Scaling by job size**: the owner's choice for later; today every worker takes any job
  (`--parallel 2` each, `--scale worker=N`).

## Tests

- `tests/test_live_redis.py` (fakeredis): wake-ups, a stream surviving a Redis drop, the
  kill switch across two Services, the no-Redis path.
- `tests/test_cloud_mode.py`: a start becomes a job that a worker runs, plan models and a
  missing key refused, Postgres and token required, idempotent starts, health, desktop mode
  unchanged.
- `tests/e2e/test_compose.py` (`AICORP_COMPOSE_TESTS=1`, Docker): a demo run on the stack,
  a worker killed mid-run, the missing-key message.
