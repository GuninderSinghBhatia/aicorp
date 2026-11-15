# aicorp sandbox image (Part C 2.11, V3). Tag: aicorp-sandbox:py313 (settings.sandbox_image).
# Build: docker build -t aicorp-sandbox:py313 docker/
# Holds only the runtime that generated code and the tester need: Python 3.13, pytest and
# ruff (pinned to the versions in uv.lock). No secrets, no source code, no network at
# runtime (aicorp starts containers with --network none).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN pip install --no-cache-dir pytest==9.2.0 ruff==0.17.5 \
    && useradd --create-home --uid 1000 --shell /usr/sbin/nologin sandbox \
    && mkdir -p /workspace \
    && chown sandbox:sandbox /workspace

USER sandbox
WORKDIR /workspace

# aicorp overrides this with `sleep infinity` and runs commands via `docker exec`.
CMD ["sleep", "infinity"]
