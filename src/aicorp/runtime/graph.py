"""LangGraph StateGraph. S3 Runtime implements. Part C 2.4.

Nodes: ceo_plan -> human_gate (interrupt) -> apply_org -> dispatcher <-> agent_turn (Send,
parallel) ... -> tester_branch -> finish. The graph is fixed; agents are rows.
"""

from __future__ import annotations

from typing import Any

from aicorp.services import Services


def build_graph(services: Services, checkpointer: Any) -> Any:
    """Return the compiled graph (CompanyState) with the given checkpointer."""
    raise NotImplementedError("S3 Runtime")
