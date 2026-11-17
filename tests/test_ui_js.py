"""Runs the office UI's JavaScript tests (tests/ui/*.test.mjs) with `node --test`.

Skipped when node is not installed. Node 22 reads a bare directory argument as a module
path, so the suite is passed as a glob, which `node --test` expands itself.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
UI_TESTS = sorted((ROOT / "tests" / "ui").glob("*.test.mjs"))
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_ui_js_suite() -> None:
    assert UI_TESTS, "no tests/ui/*.test.mjs found"
    proc = subprocess.run(
        [NODE, "--test", "tests/ui/*.test.mjs"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert proc.returncode == 0, proc.stdout[-6000:] + proc.stderr[-2000:]
