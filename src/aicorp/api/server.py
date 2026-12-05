"""`aicorp serve` (stream S1 implements).

    aicorp serve [--host 127.0.0.1] [--port 8765] [--fake] [--demo todo|shortener|content]

Runs uvicorn on create_app(settings, fake=, demo=). Binds to 127.0.0.1 by default: V4 has
no auth (that is V5), so it must not listen on other interfaces unless the owner asks
with --host. Prints the URL. Returns the process exit code.
"""

from __future__ import annotations

import argparse
import sys

from aicorp.config import Settings

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def server_url(host: str, port: int) -> str:
    shown = "127.0.0.1" if host in ("0.0.0.0", "") else host
    if ":" in shown and not shown.startswith("["):
        shown = f"[{shown}]"  # IPv6 literal
    return f"http://{shown}:{port}/"


def cli_serve(args: argparse.Namespace, settings: Settings) -> int:
    import uvicorn

    from aicorp.api.app import create_app

    from aicorp.api.queue_runner import CloudConfigError, env_fake

    host = getattr(args, "host", None) or DEFAULT_HOST
    port = int(getattr(args, "port", None) or DEFAULT_PORT)
    fake = bool(getattr(args, "fake", False)) or env_fake()
    demo = getattr(args, "demo", None) if fake else None
    # A non-wildcard --host is also a name the server answers to (Host allowlist).
    extra = [] if host in ("0.0.0.0", "::", "") else [host]
    try:
        app = create_app(settings, fake=fake, demo=demo, allowed_hosts=extra, bind_host=host)
    except CloudConfigError as exc:
        print(f"aicorp serve: {exc}", file=sys.stderr, flush=True)
        return 2
    mode = f" (fake LLM, demo: {demo or 'todo'})" if fake else ""
    if settings.mode == "cloud":
        mode += " [cloud mode: runs go to the workers]"
    print(f"AI Corporation office: {server_url(host, port)}{mode}", flush=True)
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(f"warning: listening on {host}; V4 has no authentication.", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    try:
        uvicorn.run(app, host=host, port=port, log_level="warning")
    except KeyboardInterrupt:
        pass
    return 0
