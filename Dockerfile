# AI Corp cloud image (docs/cloud.md, docker/compose.yaml): one image for the API server
# (`serve`) and the workers (`worker`). Runs as the non-root user aicorp; all state lives in
# Postgres and Redis plus the /data volume (workspaces, task worktrees, settings files).
FROM python:3.13-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_CACHE_DIR=/tmp/uv-cache \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PYTHONUNBUFFERED=1 \
    AICORP_HOME=/data

WORKDIR /app
# Dependencies first (cached while only the source changes). The `desktop` extra is pytest:
# the tester agent runs each project's tests with the app's Python.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --extra cloud --extra desktop --no-dev --no-install-project \
 && rm -rf /tmp/uv-cache
COPY src ./src
RUN uv sync --frozen --extra cloud --extra desktop --no-dev \
 && rm -rf /tmp/uv-cache

RUN useradd --create-home --uid 10001 aicorp \
 && mkdir -p /data \
 && chown -R aicorp:aicorp /data
USER aicorp
# Agents commit in their workspaces; give git an identity for this user.
RUN git config --global user.name "AI Corp" \
 && git config --global user.email "aicorp@localhost" \
 && git config --global init.defaultBranch main
VOLUME ["/data"]
EXPOSE 8765

ENTRYPOINT ["uv", "run", "--no-sync", "aicorp"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8765"]
