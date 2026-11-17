"""Runs the browser voice module's node tests (tests/ui_voice/*.test.mjs)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_voice_js_node_tests() -> None:
    proc = subprocess.run(
        [NODE, "--test", "tests/ui_voice/*.test.mjs"],
        check=False, cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
