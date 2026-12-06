"""The Codex CLI (`codex`) on this computer: is it installed and signed in, and the
environment a Codex builder runs with (runtime/codex_builder.py).

AI Corp never signs in to Codex itself and never reads Codex's credential files: the owner
runs `codex login` in a terminal (their ChatGPT plan), and AI Corp only asks
`codex login status`. For a seat on an OpenAI API key, the key is handed to that one
`codex exec` process as CODEX_API_KEY; for a ChatGPT plan seat every API key is stripped so
usage counts against the plan.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from typing import Any

LOGIN_COMMAND = "codex login"
INSTALL_URL = "https://developers.openai.com/codex/cli"
STATUS_TTL_S = 15.0

# Never inherited by `codex`: a key here would bill the API instead of the plan.
_STRIP_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

_cache: dict[str, Any] = {"at": 0.0, "value": None}
_cache_lock = threading.Lock()


def cli_path() -> str | None:
    return shutil.which("codex")


def cli_env(api_key: str | None = None) -> dict[str, str]:
    """This process's environment minus every API key; plus CODEX_API_KEY when given."""
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    if api_key:
        env["CODEX_API_KEY"] = api_key
    return env


def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _read_status(path: str) -> dict[str, Any]:
    try:
        proc = subprocess.run([path, "login", "status"], env=cli_env(),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=20, check=False,
                              creationflags=_no_window())
    except (OSError, subprocess.SubprocessError):
        return {"installed": True, "signed_in": False, "mode": "",
                "error": "could not read `codex login status`"}
    said = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
    signed_in = proc.returncode == 0
    mode = ("chatgpt" if "chatgpt" in said else "api_key" if "api key" in said else "") \
        if signed_in else ""
    # Only what the panel needs: never the email or account id.
    return {"installed": True, "signed_in": signed_in, "mode": mode}


def status(*, refresh: bool = False) -> dict[str, Any]:
    """{installed, signed_in, mode, login_command, install_url}; cached STATUS_TTL_S."""
    now = time.monotonic()
    with _cache_lock:
        if not refresh and _cache["value"] is not None and now - _cache["at"] < STATUS_TTL_S:
            return dict(_cache["value"])
    path = cli_path()
    value = ({"installed": False, "signed_in": False, "mode": ""} if not path
             else _read_status(path))
    value["login_command"] = LOGIN_COMMAND
    value["install_url"] = INSTALL_URL
    with _cache_lock:
        _cache.update(at=time.monotonic(), value=value)
    return dict(value)


def forget_status() -> None:
    with _cache_lock:
        _cache.update(at=0.0, value=None)
