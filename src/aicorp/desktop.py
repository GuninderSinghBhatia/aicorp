"""Desktop mode: the packaged Windows app sets AICORP_DESKTOP=1 for its server."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

ENV_VAR = "AICORP_DESKTOP"


def is_desktop(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return env.get(ENV_VAR) == "1"


def open_folder(path: Path) -> None:
    """Show a folder in Windows Explorer (tests replace this)."""
    os.startfile(path)  # type: ignore[attr-defined]  # Windows only


def keyring_service() -> str:
    """Desktop installs keep their secrets apart from a dev checkout's."""
    return "aicorp-desktop" if is_desktop() else "aicorp"
