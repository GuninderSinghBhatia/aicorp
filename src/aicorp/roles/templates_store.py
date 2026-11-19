"""Company templates: save an approved org chart, load it for a later run. V2 stream S4
Templates implements. Part C 2.13. Signatures FROZEN (CLI and runtime call them)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from aicorp.errors import AicorpError
from aicorp.models.org import SYSTEM, AgentSpec, Limits
from aicorp.redact import redact
from aicorp.roles import ceo as ceo_role
from aicorp.runtime.run_ops import run_settings

if TYPE_CHECKING:
    from aicorp.services import Services

# Same rule as built-in names: letters, digits, "_" and "-" only (no path characters).
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# Roles the runtime creates itself; never seats in a saved template.
_RUNTIME_ROLES = frozenset({"ceo", "tester", "hr"})
# Hired sub-agents' prompts were written by an LLM at run time and are never saved (a
# saved prompt would reach the next run's CEO: prompt injection and data leak). An
# optional seat always carries this fixed prompt instead.
OPTIONAL_SEAT_PROMPT = (
    "You are a sub-agent hired by a seat to help with one sub-task. Do only the task in "
    "the memo from the agent that hired you, then report back to it.\n"
)


class TemplateError(AicorpError):
    """A template cannot be saved (bad name, run not finished, no approved org chart).
    An AicorpError so the CLI prints it and exits 1 instead of a traceback."""


def validate_template_name(name: str) -> str:
    """Return the name if it is a plain identifier; raise TemplateError otherwise."""
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise TemplateError(
            f"invalid template name {name!r}: use 1-64 letters, digits, '_' or '-'"
        )
    return name


def _is_builtin(name: str) -> bool:
    return (ceo_role.TEMPLATES_DIR / f"{name}.yaml").is_file()


def _share(usd: float, cap: float) -> float:
    return round(usd / cap, 6) if cap > 0 else 0.0


def _clean(text: str, run_id: str) -> str:
    """No secrets and no run ids in saved prompts."""
    return redact(text or "").replace(run_id, "<run>").strip() + "\n"


def template_from_run(services: "Services", run_id: str, name: str) -> str:
    """YAML text in the same shape as roles/templates/code_company.yaml, built from the
    run's approved org chart (seats as budget shares of the run's cap, can_hire,
    max_children, prompts) plus hired sub-agents as optional seats. No secrets.

    Seat shares come from the budgets apply_org actually gave (team_agent_specs scales a
    proposal down to fit the cap), divided by the run's cap. Hired sub-agents are kept
    as `optional: true` seats (with `hired_by`) only if they spent money, i.e. did work,
    and keep only name/role/team/tools/budget_share/hired_by: their LLM-written prompt is
    dropped for OPTIONAL_SEAT_PROMPT, and a sub-agent whose name, role or team is not a
    plain identifier is skipped. The ceo/tester/hr sections always come from the built-in
    template. The doc carries `saved_from_run: true` so build_plan_messages labels the
    seat prompts (written by an LLM in that run) as untrusted data."""
    validate_template_name(name)
    store = services.store
    run = store.get_run(run_id)
    proposal = run.approved_proposal
    if proposal is None:
        raise TemplateError(f"run has no approved org chart (status: {run.status})")
    cap = run.company_budget_usd
    rs = run_settings(services.settings, run)
    builtin = ceo_role.load_template(ceo_role.DEFAULT_TEMPLATE)
    try:  # V3: keep the source template's domain, rubric and ceo/tester/hr sections
        source = resolve_template(services, run.template)
    except Exception:  # noqa: BLE001 - a deleted saved template falls back to built-in
        source = builtin

    ceo_spec = ceo_role.ceo_agent_spec(run_id, rs)  # throwaway; sizes the team budgets
    applied = {s.name: s for s in ceo_role.team_agent_specs(run_id, proposal, ceo_spec, rs)}

    roles: list[dict[str, Any]] = []
    for r in proposal.roles:
        spec = applied.get(r.name)
        seat: dict[str, Any] = {
            "name": r.name,
            "role": r.role,
            "team": r.team,
            "budget_share": _share(spec.budget_usd if spec else r.budget_usd, cap),
        }
        if spec is not None and spec.can_hire:
            seat["can_hire"] = True
            seat["max_children"] = spec.max_children
        seat["tools"] = list(spec.tools if spec else r.tools)
        seat["system_prompt"] = _clean(r.system_prompt, run_id)
        roles.append(seat)

    agents = store.list_agents(run_id)
    by_id = {a.id: a for a in agents}
    spent = store.spend_by_agent(run_id)
    seat_names = {r.name for r in proposal.roles}
    for a in sorted(agents, key=lambda x: (x.depth, x.created_at)):
        if (a.name in seat_names or a.role in _RUNTIME_ROLES or a.protected
                or a.depth < 2 or spent.get(a.id, 0.0) <= 0):
            continue
        if not all(_NAME_RE.match(x or "") for x in (a.name, a.role, a.team)):
            continue  # free text an LLM chose; never carried into the next run
        parent = by_id.get(a.parent_id or "")
        hired_by = parent.name if parent and _NAME_RE.match(parent.name) else None
        roles.append({
            "name": a.name,
            "role": a.role,
            "team": a.team,
            "optional": True,
            "hired_by": hired_by,
            "budget_share": _share(a.budget_usd, cap),
            "tools": [t for t in a.tools if _NAME_RE.match(t)],
            "system_prompt": OPTIONAL_SEAT_PROMPT,
        })

    def section(key: str) -> dict[str, Any]:
        src = dict(source.get(key) or builtin.get(key) or {})
        out = {k: src[k] for k in ("name", "team", "budget_share") if k in src}
        out["system_prompt"] = _clean(str(src.get("system_prompt", "")), run_id)
        return out

    doc: dict[str, Any] = {
        "name": name,
        "description": f"Saved from a finished run of template {run.template!r}.",
        "saved_from_run": True,
        "default_test_command": proposal.test_command,
        "domain": ceo_role.template_domain(source),
        "ceo": section("ceo"),
        "tester": section("tester"),
        "hr": section("hr"),
        "roles": roles,
    }
    if proposal.rubric:
        doc["rubric"] = [_clean(r, run_id).strip() for r in proposal.rubric]
    text = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=100)
    return "# Company template saved from an approved org chart. Part C 2.13.\n" + text


def save_template(services: "Services", run_id: str, name: str, *,
                  force: bool = False) -> str:
    """template_from_run + store.save_template (emits template.saved). Only finished runs.
    Returns the YAML text. Built-in names cannot be shadowed. An existing saved template
    of the same name is never overwritten silently: TemplateError unless force=True."""
    validate_template_name(name)
    if _is_builtin(name):
        raise TemplateError(f"{name!r} is a built-in template name; pick another")
    if not force and services.store.get_template(name) is not None:
        raise TemplateError(
            f"template {name!r} already exists; pick another name or pass --force to "
            "overwrite it"
        )
    run = services.store.get_run(run_id)
    if run.status != "finished":
        raise TemplateError(f"only finished runs can be saved (status: {run.status})")
    text = template_from_run(services, run_id, name)
    services.store.save_template(name, text, run_id=run_id, actor_id=SYSTEM)
    return text


def resolve_template(services: "Services", name: str) -> dict[str, Any]:
    """Saved (DB) template first, then built-in YAML (roles/templates/<name>.yaml).
    Raises FileNotFoundError if neither exists.

    Invalid names (path characters) read as unknown. Saved templates get
    `saved_from_run: True` (and the built-in CEO prompt); built-ins get False. The result
    also carries a `limits` key (max_depth, max_agents, max_children_per_agent from
    settings) so build_plan_messages can tell the CEO the hiring limits."""
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise FileNotFoundError(f"unknown template: {name!r}")
    text = services.store.get_template(name)
    if text is not None:
        data = yaml.safe_load(text)
        if not isinstance(data, dict):
            raise FileNotFoundError(f"saved template {name!r} is not a mapping")
        data.setdefault("name", name)
        # Saved from a run: seat prompts were LLM-written (build_plan_messages labels
        # them untrusted) and the CEO prompt always comes from the built-in template.
        data["saved_from_run"] = True
        builtin_ceo = ceo_role.load_template(ceo_role.DEFAULT_TEMPLATE).get("ceo") or {}
        data["ceo"] = {**(data.get("ceo") if isinstance(data.get("ceo"), dict) else {}),
                       "system_prompt": builtin_ceo.get("system_prompt", "")}
    else:
        data = dict(ceo_role.load_template(name))  # FileNotFoundError when unknown
        data["saved_from_run"] = False
    limits: Limits = services.settings.limits
    data["limits"] = {
        "max_depth": limits.max_depth,
        "max_agents": limits.max_agents,
        "max_children_per_agent": limits.max_children_per_agent,
    }
    return data


# ---- org view -------------------------------------------------------------------------


def _usd(x: float) -> str:
    return f"${x:.4f}"


def _line(a: AgentSpec, spent: dict[str, float]) -> str:
    return (f"{a.name} ({a.role}, {a.team}) {a.status} "
            f"budget {_usd(a.budget_usd)} spent {_usd(spent.get(a.id, 0.0))}")


def org_tree(services: "Services", run_id: str) -> str:
    """Text tree of the org for `aicorp org <run_id>`: one line per agent, indented by
    parent, with role, team, status, budget, spent; protected agents (tester, HR)
    listed separately under "independent"."""
    store = services.store
    run = store.get_run(run_id)
    agents = sorted(store.list_agents(run_id), key=lambda a: (a.depth, a.created_at, a.name))
    spent = store.spend_by_agent(run_id)
    independent = [a for a in agents if a.protected]
    company = [a for a in agents if not a.protected]
    ids = {a.id for a in company}
    children: dict[str | None, list[AgentSpec]] = {}
    for a in company:
        parent = a.parent_id if a.parent_id in ids else None
        children.setdefault(parent, []).append(a)

    lines = [f"Org of run {run_id} ({run.status})"]

    def walk(parent: str | None, indent: int) -> None:
        for a in children.get(parent, []):
            lines.append("  " * indent + _line(a, spent))
            walk(a.id, indent + 1)

    walk(None, 0)
    if not company:
        lines.append("(no company agents)")
    lines.append("independent:")
    lines.extend("  " + _line(a, spent) for a in independent)
    if not independent:
        lines.append("  (none)")
    lines.append("totals:")
    lines.append(f"  company spent {_usd(services.ledger.company_spent(run_id))} "
                 f"/ cap {_usd(run.company_budget_usd)}")
    for team in sorted({a.team for a in agents}):
        lines.append(f"  team {team}: spent {_usd(services.ledger.team_spent(run_id, team))} "
                     f"/ budget {_usd(services.ledger.team_budget(run_id, team))}")
    lines.append(f"  hiring freeze: {'on' if run.hiring_frozen else 'off'}")
    return "\n".join(lines)


# ---- V6: portable template files (FROZEN signatures, Phase 0; stream S3 implements) ----
#
# export_template writes one self-contained YAML file (format marker
# `aicorp_template: 1`) for a built-in or saved template, with secrets scrubbed
# (aicorp.redact + secret-looking keys dropped) and emits template.exported.
# import_template validates such a file (schema, name, roles; never a ceo/tester/hr seat
# prompt override from outside: those sections are dropped and the built-in ones used),
# scrubs it again, marks seat prompts as untrusted (saved_from_run-style), saves it under
# <home>/templates/<name>.yaml (refuses an existing name without force) and emits
# template.imported. Template events go on the pseudo-run id "templates".


def export_template(services: "Services", name: str, path: Path, *,
                    force: bool = False) -> Path:
    raise NotImplementedError("V6 S3 implements export_template")


def import_template(services: "Services", path: Path, *, name: str | None = None,
                    force: bool = False) -> str:
    raise NotImplementedError("V6 S3 implements import_template")


def template_library(services: "Services") -> list[dict[str, Any]]:
    """Built-in and saved templates for `aicorp templates` and the UI library:
    [{"name", "builtin", "domain", "roles": [...], "description", "saved_from_run"}]."""
    raise NotImplementedError("V6 S3 implements template_library")
