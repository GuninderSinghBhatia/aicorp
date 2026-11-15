"""Scripted demo companies for `aicorp run --fake` (no API keys needed).

--demo todo       V1 demo: a CLI todo app (aicorp.demo.todo_script).
--demo shortener  V2 demo: a URL shortener API with a spec gap, a hire and, with
                  --budget 0.5, the HR hiring freeze (aicorp.demo.v2_script).
--demo content    V3 demo: with --template auto the CEO picks the content studio and the
                  team writes 3 short-video scripts, edit notes and a posting schedule
                  (aicorp.demo.content_script).
"""

from aicorp.demo.content_script import CONTENT_DEMO_GOAL, build_content_demo_llm
from aicorp.demo.todo_script import DEMO_GOAL, build_demo_llm
from aicorp.demo.v2_script import (
    FREEZE_DEMO_BUDGET_USD,
    V2_DEMO_GOAL,
    build_v2_demo_llm,
)

DEMOS = ("todo", "shortener", "content")

__all__ = [
    "CONTENT_DEMO_GOAL",
    "DEMOS",
    "DEMO_GOAL",
    "FREEZE_DEMO_BUDGET_USD",
    "V2_DEMO_GOAL",
    "build_content_demo_llm",
    "build_demo_llm",
    "build_v2_demo_llm",
]
