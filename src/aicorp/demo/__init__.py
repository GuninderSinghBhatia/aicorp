"""Scripted demo companies for `aicorp run --fake` (no API keys needed).

--demo todo       V1 demo: a CLI todo app (aicorp.demo.todo_script).
--demo shortener  V2 demo: a URL shortener API with a spec gap, a hire and, with
                  --budget 0.5, the HR hiring freeze (aicorp.demo.v2_script).
"""

from aicorp.demo.todo_script import DEMO_GOAL, build_demo_llm
from aicorp.demo.v2_script import FREEZE_DEMO_BUDGET_USD, V2_DEMO_GOAL, build_v2_demo_llm

DEMOS = ("todo", "shortener")

__all__ = [
    "DEMOS",
    "DEMO_GOAL",
    "FREEZE_DEMO_BUDGET_USD",
    "V2_DEMO_GOAL",
    "build_demo_llm",
    "build_v2_demo_llm",
]
