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


UI_SCRIPTS = sorted((ROOT / "src" / "aicorp" / "ui").rglob("*.js"))


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("script", UI_SCRIPTS, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_ui_script_parses_as_a_module(script: Path, tmp_path: Path) -> None:
    """The page loads these as ES modules, where a name declared twice (two `function
    sizeText`) is a SyntaxError that blanks the whole office. `node --check` on a .js file
    reads it as a classic script and lets that through, so check a .mjs copy."""
    copy = tmp_path / (script.stem + ".mjs")
    copy.write_bytes(script.read_bytes())
    proc = subprocess.run([NODE, "--check", str(copy)], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
    assert proc.returncode == 0, proc.stderr[-2000:]
