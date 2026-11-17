"""V4 integration: the UI's JavaScript reducer (ui/state.js) and the Python replay
(bus/replay.py) fold the same recorded event logs into the SAME snapshot. This is what
makes "UI state is derived only from the event stream" checkable: both read only events,
and they agree. Also checks every prefix of one fixture (replay scrubbing)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from aicorp.bus.replay import snapshot
from aicorp.models.events import Event

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = sorted((ROOT / "tests" / "fixtures").glob("v4_*.events.json"))
STATE_JS = (ROOT / "src" / "aicorp" / "ui" / "state.js").as_uri()

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

_JS = """
import { foldAll, view } from %s;
import { readFileSync } from "node:fs";
const events = JSON.parse(readFileSync(process.argv[1], "utf8"));
const cuts = JSON.parse(process.argv[2]);
const out = cuts.map((k) => view(foldAll(k === null ? events : events.slice(0, k))));
process.stdout.write(JSON.stringify(out));
"""


def _js_views(path: Path, cuts: list[int | None]) -> list[dict[str, Any]]:
    script = _JS % json.dumps(STATE_JS)
    proc = subprocess.run([NODE, "--input-type=module", "-e", script, str(path),
                           json.dumps(cuts)],
                          capture_output=True, text=True, encoding="utf-8", check=False)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _py_view(events: list[Event], k: int | None) -> dict[str, Any]:
    chosen = events if k is None else events[:k]
    return json.loads(snapshot(chosen).model_dump_json())


def _same(a: Any, b: Any, where: str = "$") -> None:
    if isinstance(a, float) or isinstance(b, float):
        assert isinstance(a, int | float) and isinstance(b, int | float), where
        assert abs(a - b) <= 1e-9, f"{where}: {a} != {b}"
    elif isinstance(a, dict):
        assert isinstance(b, dict), where
        assert list(a) == list(b), f"{where}: keys {list(a)} != {list(b)}"
        for key in a:
            _same(a[key], b[key], f"{where}.{key}")
    elif isinstance(a, list):
        assert isinstance(b, list) and len(a) == len(b), f"{where}: length"
        for i, (x, y) in enumerate(zip(a, b, strict=True)):
            _same(x, y, f"{where}[{i}]")
    else:
        assert a == b, f"{where}: {a!r} != {b!r}"


def _load(path: Path) -> list[Event]:
    return [Event.model_validate(e) for e in json.loads(path.read_text(encoding="utf-8"))]


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.name.split(".")[0])
def test_js_reducer_matches_python_replay(path: Path) -> None:
    events = _load(path)
    [js] = _js_views(path, [None])
    _same(_py_view(events, None), js)


def test_every_prefix_matches_for_scrubbing() -> None:
    path = ROOT / "tests" / "fixtures" / "v4_todo_meeting.events.json"
    events = _load(path)
    cuts: list[int | None] = list(range(0, len(events) + 1))
    for k, js in zip(cuts, _js_views(path, cuts), strict=True):
        _same(_py_view(events, k), js, f"prefix[{k}]")
