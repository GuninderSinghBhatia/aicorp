"""V6 Phase 0: the frozen V6 surface exists and the pre-wired hooks are pass-through."""

from __future__ import annotations

import pytest

from aicorp.cli import build_parser
from aicorp.models.events import EventType


def test_v6_event_types_exist() -> None:
    for name in ("job.queued", "job.claimed", "job.done", "org.forecast", "handbook.entry",
                 "template.exported", "template.imported"):
        assert EventType(name)


@pytest.mark.parametrize("argv", [
    ["submit", "Build X", "--yes"], ["worker", "--once", "--fake"], ["jobs", "--json"],
    ["routing", "suggest"], ["forecast", "r1"], ["handbook"],
    ["template-export", "code_company", "out.yaml"], ["template-import", "in.yaml", "--force"],
])
def test_v6_cli_commands_parse(argv: list[str]) -> None:
    assert build_parser().parse_args(argv).command == argv[0]


def test_v6_modules_import() -> None:
    from aicorp.api import library  # noqa: F401
    from aicorp.economics import forecast, routing  # noqa: F401
    from aicorp.roles import handbook, templates_store  # noqa: F401
    from aicorp.runtime import queue

    job = queue.Job(run_id="r1", kind="start", args={"goal": "g"})
    assert job.status == "queued" and job.attempts == 0
    assert callable(templates_store.export_template)
