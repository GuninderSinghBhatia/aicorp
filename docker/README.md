# aicorp sandbox image

Every agent and tester command runs in the run's sandbox (`src/aicorp/workspace/sandbox.py`).
In docker mode that is one container per run, started from this image.

## Build

From the repository root, with Docker running:

```
docker build -t aicorp-sandbox:py313 docker/
docker image ls aicorp-sandbox:py313
```

The image is `python:3.13-slim` plus pytest and ruff (pinned to `uv.lock`) and a non-root
user `sandbox` (uid 1000). Expected size: about 180 to 220 MB (the slim base is about
150 MB; pytest and ruff add about 30 MB). The tag must match `settings.sandbox_image`
(default `aicorp-sandbox:py313`); when you bump pytest or ruff in `uv.lock`, bump the pins
in the Dockerfile and rebuild.

## Enable

```
AICORP_SANDBOX=docker   # always docker; a stopped daemon is an error (no silent fallback)
AICORP_SANDBOX=auto     # docker when `docker info` answers within 5s, else subprocess
AICORP_SANDBOX=subprocess  # default: the V1 runner, NOT a security boundary
```

PowerShell: `$env:AICORP_SANDBOX = "docker"`.

## What the container gets

`docker run -d --name aicorp-<run_id> --network none --cpus <sandbox_cpus>
--memory <sandbox_memory> --pids-limit 256 --read-only --tmpfs /tmp
--security-opt no-new-privileges --cap-drop ALL -v <workspace>:/workspace -w /workspace
aicorp-sandbox:py313 sleep infinity`

- Only the run's workspace is mounted (read-write). The aicorp home, the SQLite DBs and the
  tester dir (hidden tests) are never mounted.
- Commands run with `docker exec`; their environment is only `PYTHONDONTWRITEBYTECODE=1`,
  `PYTHONIOENCODING=utf-8`, `HOME=/tmp`. No host variables, no API keys.
- Timeout or kill switch: the whole container is killed (background processes too) and
  recreated on the next command. The run's `finish` step removes it (`docker rm -f`).
- Commands that need read-only extra mounts run in a short-lived `docker run --rm`
  container with the same limits, the workspace, and `-v <host>:/mnt/<name>:ro`.

## Verify

```
uv run pytest -q tests/test_sandbox_docker_integration.py
```

These tests skip when the daemon is not answering.

Leftover containers after a crash: `docker ps -a --filter name=aicorp-` and
`docker rm -f <name>`.

## V7: per-agent sandboxes, limits, egress allowlist

- `AICORP_SANDBOX_PER_AGENT=1`: one container per agent (`aicorp-<run>-<agent>`) plus a separate one for the tester; only the project workspace is shared. Each gets a private `/scratch` tmpfs sized `sandbox_disk_mb`.
- Limits: `--cpus`, `--memory`, per-command wall time (`sandbox_wall_s`), `/scratch` size. `sandbox_create(limits)` can only lower them.
- `sandbox_network_allow` (hostnames): containers join the internal network `aicorp-egress` and reach only an in-process allowlisting proxy (`workspace/egress.py`) through `HTTP(S)_PROXY`. Untested against a Docker daemon; see docs/decisions.md "V7 S1 Sandbox".
- Docker runtime is billed at `sandbox_usd_per_second` per agent.
