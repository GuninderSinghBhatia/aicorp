"""`aicorp serve` (stream S1 implements).

    aicorp serve [--host 127.0.0.1] [--port 8765] [--fake] [--demo todo|shortener|content]

Runs uvicorn on create_app(settings, fake=, demo=). Binds to 127.0.0.1 by default: V4 has
no auth (that is V5), so it must not listen on other interfaces unless the owner asks
with --host. Prints the URL. Returns the process exit code.
"""

from __future__ import annotations

import argparse

from aicorp.config import Settings

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def cli_serve(args: argparse.Namespace, settings: Settings) -> int:
    raise NotImplementedError
