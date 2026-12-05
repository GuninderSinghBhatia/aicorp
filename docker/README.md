# AI Corp cloud stack (docker compose)

Runs AI Corp the way a hosted service would, on your own machine: an API server, two
workers, Postgres and Redis. Projects keep running on the workers when you close the
browser. How it works: [docs/cloud.md](../docs/cloud.md).

## Start

```sh
cd docker
cp .env.example .env        # then fill in POSTGRES_PASSWORD and AICORP_API_TOKEN
docker compose up -d --build
```

Open `http://127.0.0.1:8765/?token=<AICORP_API_TOKEN>`. The token is stored in a cookie,
so later visits need only `http://127.0.0.1:8765/`. The port listens on this computer
only (`127.0.0.1`); set `AICORP_PORT` in `.env` if the desktop app already uses 8765.

Without `POSTGRES_PASSWORD` or `AICORP_API_TOKEN`, `docker compose` stops before starting
anything and names the missing variable.

## Real runs and the demo

- `AICORP_FAKE=1` (the default in `.env.example`) runs the scripted demo company: no model
  calls, no cost.
- For real runs set `AICORP_FAKE=0` and `ANTHROPIC_API_KEY` to a Console API key with
  credit, then `docker compose up -d`. Without a key the page says so and a project start
  is refused with that reason.
- The Claude plan and ChatGPT plan logins are for personal use in the desktop app only.
  Cloud mode refuses them: pick Console / API models for every seat.

## Day to day

| What | Command |
|---|---|
| Status | `docker compose ps` |
| Logs | `docker compose logs -f api worker` |
| More workers | `docker compose up -d --scale worker=4` |
| Stop (keeps data) | `docker compose down` |
| Stop and delete all data | `docker compose down -v` |
| Update after a code change | `docker compose up -d --build` |

A worker that dies mid-run leaves its job claimed; after the lease (`AICORP_JOB_LEASE_S`,
60 s here) another worker continues the run from its last checkpoint.

## Where data lives

| Volume | Holds |
|---|---|
| `pgdata` | Postgres: runs, events, memos, the budget ledger, jobs, graph checkpoints |
| `redisdata` | Redis: live wake-ups and the kill-switch mirror (safe to lose) |
| `aicorp-data` | `/data`: project workspaces, task worktrees, settings files |

Secrets live only in `docker/.env`, which git ignores.

## Tests

```sh
AICORP_COMPOSE_TESTS=1 uv run pytest tests/e2e/test_compose.py -q
```

They build the image, start their own compose project on port 8799
(`AICORP_COMPOSE_TEST_PORT`), run a demo project, kill a worker mid-run, and remove everything afterwards.
