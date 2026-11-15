"""Company templates: save an approved org chart, load it for a later run. V2 stream S4
Templates implements. Part C 2.13. Signatures FROZEN (CLI and runtime call them)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aicorp.services import Services


def template_from_run(services: "Services", run_id: str, name: str) -> str:
    """YAML text in the same shape as roles/templates/code_company.yaml, built from the
    run's approved org chart (seats as budget shares of the run's cap, can_hire,
    max_children, prompts) plus hired sub-agents as optional seats. No secrets."""
    raise NotImplementedError("V2 S4 Templates")


def save_template(services: "Services", run_id: str, name: str) -> str:
    """template_from_run + store.save_template (emits template.saved). Only finished runs.
    Returns the YAML text."""
    raise NotImplementedError("V2 S4 Templates")


def resolve_template(services: "Services", name: str) -> dict[str, Any]:
    """Saved (DB) template first, then built-in YAML (roles/templates/<name>.yaml).
    Raises FileNotFoundError if neither exists."""
    raise NotImplementedError("V2 S4 Templates")


def org_tree(services: "Services", run_id: str) -> str:
    """Text tree of the org for `aicorp org <run_id>`: one line per agent, indented by
    parent, with role, team, status, budget, spent; protected agents (tester, HR)
    listed separately under "independent"."""
    raise NotImplementedError("V2 S4 Templates")
