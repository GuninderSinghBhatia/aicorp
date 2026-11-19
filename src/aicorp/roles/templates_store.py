"""Company templates: save an approved org chart, load it for a later run. V2 stream S4
Templates implements. Part C 2.13. Signatures FROZEN (CLI and runtime call them)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from aicorp.errors import AicorpError
from aicorp.models.events import EventType
from aicorp.models.org import OWNER, SYSTEM, AgentSpec, Limits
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


TEMPLATES_RUN_ID = "templates"  # pseudo-run id for template.* events (V6 Phase 0)
PORTABLE_FORMAT = 1
_MAX_FILE_BYTES = 256 * 1024
_MAX_SEATS = 20
_MAX_PROMPT_CHARS = 4000
_MAX_TEXT_CHARS = 500
_MAX_RUBRIC = 20
_SECTION_KEYS = ("ceo", "tester", "hr")
_TOP_KEYS = ("name", "description", "domain", "default_test_command", "rubric", "roles")
_SEAT_KEYS = ("name", "role", "team", "optional", "hired_by", "budget_share", "can_hire",
              "max_children", "tools", "system_prompt")
# Key names that look like they hold a credential: dropped wherever they appear.
_SECRET_KEY_RE = re.compile(
    r"(key|token|secret|passw|pwd|credential|auth|cookie|session|dsn|database_url|"
    r"private|cert|env)", re.I)
# Credentials redact() leaves alone in prose: "password: hunter2", "token is abc...".
_LOOSE_SECRET = re.compile(
    r"(?i)\b(pass(?:word|wd|phrase)?|pwd|secret|token|api[_ -]?key|access[_ -]?key|"
    r"private[_ -]?key|credentials?)(\s*(?:is|was|=|:|->)\s*)([\"']?)([^\s\"',;]{4,})\3")
# Any env-style assignment (UPPER_SNAKE=value) inside template text.
_ENV_ASSIGNMENT = re.compile(r"\b([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)=(\S+)")


def scrub_text(text: str) -> str:
    """redact() plus the looser rules for template and handbook text: `password: x`,
    `token is x` and any UPPER_SNAKE=value assignment have their value masked."""
    from aicorp.redact import MASK

    text = redact(str(text or ""))
    text = _LOOSE_SECRET.sub(
        lambda m: m.group(0) if m.group(4) == MASK
        else f"{m.group(1)}{m.group(2)}{m.group(3)}{MASK}{m.group(3)}", text)
    return _ENV_ASSIGNMENT.sub(lambda m: f"{m.group(1)}={MASK}", text)


_MAX_YAML_NODES = 20_000


def _expanded_size(obj: Any) -> int:
    """Size of obj with YAML aliases expanded, capped just above _MAX_YAML_NODES. A small
    file with nested anchors (a billion-laughs document) shares objects in memory but
    expands exponentially when copied; this counts each shared object once (memoised by
    id) and refuses absurd depth, so it can run before any recursive copy."""
    memo: dict[int, int] = {}
    cap = _MAX_YAML_NODES + 1

    def size(o: Any, depth: int) -> int:
        if not isinstance(o, dict | list):
            return 1
        if depth > 100:
            return cap
        key = id(o)
        if key in memo:
            return memo[key]
        total = 1
        for child in (o.values() if isinstance(o, dict) else o):
            total += size(child, depth + 1)
            if total >= cap:
                total = cap
                break
        memo[key] = total
        return total

    return size(obj, 0)


def check_structure_size(obj: Any) -> None:
    """Raise TemplateError for a document that is huge or deeply nested once expanded."""
    if _expanded_size(obj) > _MAX_YAML_NODES:
        raise TemplateError("template file is too large or too deeply nested")


def _drop_secret_keys(obj: Any, dropped: list[str], where: str = "") -> Any:
    """Copy of obj without mapping keys that look like credentials (recursively)."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            key = str(k)
            if _SECRET_KEY_RE.search(key):
                dropped.append(f"{where}{key}")
                continue
            out[key] = _drop_secret_keys(v, dropped, f"{where}{key}.")
        return out
    if isinstance(obj, list):
        return [_drop_secret_keys(v, dropped, where) for v in obj]
    return obj


def _text(value: Any, limit: int = _MAX_TEXT_CHARS) -> str:
    return scrub_text(" ".join(str(value or "").split()))[:limit]


def _portable_seat(raw: Any, i: int) -> dict[str, Any]:
    """One validated, scrubbed seat. Raises TemplateError."""
    from aicorp.tools.base import ROLE_TOOLS

    if not isinstance(raw, dict):
        raise TemplateError(f"roles[{i}] is not a mapping")
    seat: dict[str, Any] = {}
    for key in ("name", "role", "team"):
        val = str(raw.get(key) or ("engineering" if key == "team" else ""))
        if not _NAME_RE.match(val):
            raise TemplateError(f"roles[{i}].{key} {val[:64]!r} is not a plain identifier")
        seat[key] = val
    optional = bool(raw.get("optional", False))
    if seat["role"] in _RUNTIME_ROLES or (not optional and seat["role"] not in ROLE_TOOLS):
        raise TemplateError(f"roles[{i}].role {seat['role']!r} is not a seat role")
    if seat["name"].lower() in _RUNTIME_ROLES | {"owner", "system"}:
        raise TemplateError(f"roles[{i}].name {seat['name']!r} is reserved")
    try:
        share = float(raw.get("budget_share", 0.0))
    except (TypeError, ValueError):
        raise TemplateError(f"roles[{i}].budget_share is not a number") from None
    if not 0.0 <= share <= 1.0:
        raise TemplateError(f"roles[{i}].budget_share must be between 0 and 1")
    allowed = ROLE_TOOLS.get(seat["role"], [])
    tools = raw.get("tools") or []
    if not isinstance(tools, list):
        raise TemplateError(f"roles[{i}].tools is not a list")
    if optional:
        seat["optional"] = True
        hired_by = raw.get("hired_by")
        seat["hired_by"] = hired_by if isinstance(hired_by, str) and _NAME_RE.match(hired_by) \
            else None
        seat["budget_share"] = share
        seat["tools"] = [t for t in dict.fromkeys(map(str, tools)) if _NAME_RE.match(t)]
        seat["system_prompt"] = OPTIONAL_SEAT_PROMPT  # never an outside prompt
        return seat
    seat["budget_share"] = share
    if raw.get("can_hire"):
        try:
            seat["can_hire"] = True
            seat["max_children"] = max(0, min(int(raw.get("max_children", 0)), 10))
        except (TypeError, ValueError):
            raise TemplateError(f"roles[{i}].max_children is not a number") from None
    seat["tools"] = [t for t in dict.fromkeys(map(str, tools)) if t in allowed]
    prompt = raw.get("system_prompt", "")
    if not isinstance(prompt, str):
        raise TemplateError(f"roles[{i}].system_prompt is not text")
    if len(prompt) > _MAX_PROMPT_CHARS:
        raise TemplateError(f"roles[{i}].system_prompt is longer than {_MAX_PROMPT_CHARS}")
    seat["system_prompt"] = scrub_text(prompt).strip() + "\n"
    return seat


def _portable_doc(data: dict[str, Any], name: str) -> tuple[dict[str, Any], list[str]]:
    """The portable form of a template: whitelisted keys only, secret-looking keys dropped,
    every string scrubbed, ceo/tester/hr sections left out (the importer uses built-in
    ones). Returns (doc, dropped key paths). Raises TemplateError on an invalid shape."""
    from aicorp.roles.ceo import CODE_DOMAIN, CONTENT_DOMAIN, validate_test_command

    dropped: list[str] = []
    check_structure_size(data)  # before any recursive copy (YAML alias bombs)
    data = _drop_secret_keys(data, dropped)
    dropped += [k for k in data if k not in _TOP_KEYS and k not in _SECTION_KEYS
                and k not in ("aicorp_template", "saved_from_run", "limits", "imported",
                              "handbook_lessons")]
    domain = str(data.get("domain") or CODE_DOMAIN).strip().lower()
    if domain not in (CODE_DOMAIN, CONTENT_DOMAIN):
        raise TemplateError(f"unknown domain {domain!r} (use code or content)")
    roles = data.get("roles")
    if not isinstance(roles, list) or not roles:
        raise TemplateError("the template has no roles")
    seats = [_portable_seat(r, i) for i, r in enumerate(roles)]
    staffed = [s for s in seats if not s.get("optional")]
    if not staffed or len(seats) > _MAX_SEATS:
        raise TemplateError(f"a template needs 1-{_MAX_SEATS} seats")
    names = [s["name"] for s in seats]
    if len(set(names)) != len(names):
        raise TemplateError("seat names must be unique")
    if sum(s["budget_share"] for s in staffed) > 1.0 + 1e-9:
        raise TemplateError("seat budget shares add up to more than 1")
    doc: dict[str, Any] = {
        "aicorp_template": PORTABLE_FORMAT,
        "name": name,
        "description": _text(data.get("description")),
        "domain": domain,
    }
    test_cmd = data.get("default_test_command")
    if test_cmd:
        try:
            doc["default_test_command"] = validate_test_command(str(test_cmd))
        except ValueError as exc:
            raise TemplateError(f"default_test_command: {exc}") from None
    rubric = data.get("rubric") or []
    if not isinstance(rubric, list) or len(rubric) > _MAX_RUBRIC:
        raise TemplateError(f"rubric must be a list of at most {_MAX_RUBRIC} items")
    rubric = [_text(r, 300) for r in rubric if str(r or "").strip()]
    if rubric:
        doc["rubric"] = rubric
    doc["roles"] = seats
    return doc, dropped


def _builtin_for_domain(domain: str) -> dict[str, Any]:
    """ceo/tester/hr sections for an imported template come from a built-in template of
    the same domain (code_company for code)."""
    if domain == ceo_role.CODE_DOMAIN:
        return ceo_role.load_template(ceo_role.DEFAULT_TEMPLATE)
    for n in ceo_role.builtin_templates():
        t = ceo_role.load_template(n)
        if ceo_role.template_domain(t) == domain:
            return t
    return ceo_role.load_template(ceo_role.DEFAULT_TEMPLATE)


def _source_doc(services: "Services", name: str) -> tuple[dict[str, Any], bool]:
    """(template data, is_builtin) for a saved or built-in template; TemplateError if
    unknown or unreadable."""
    validate_template_name(name)
    text = services.store.get_template(name)
    if text is not None:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError:
            raise TemplateError(f"saved template {name!r} does not parse") from None
        if not isinstance(data, dict):
            raise TemplateError(f"saved template {name!r} is not a mapping")
        return data, False
    try:
        return dict(ceo_role.load_template(name)), True
    except (FileNotFoundError, ValueError):
        raise TemplateError(f"unknown template {name!r}") from None


def export_template(services: "Services", name: str, path: Path, *,
                    force: bool = False) -> Path:
    path = Path(path)
    data, builtin = _source_doc(services, name)
    if path.exists() and not force:
        raise TemplateError(f"{path} already exists; pass --force to overwrite it")
    doc, dropped = _portable_doc(data, name)
    text = ("# aicorp portable company template (secrets scrubbed). Import with:\n"
            "#   aicorp template-import <this file> [--name NAME]\n"
            + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=100))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    services.store.events.emit(
        TEMPLATES_RUN_ID, EventType.TEMPLATE_EXPORTED, OWNER,
        payload={"name": name, "builtin": builtin, "file": path.name,
                 "seats": len(doc["roles"]), "dropped_keys": dropped[:50]})
    return path


def import_template(services: "Services", path: Path, *, name: str | None = None,
                    force: bool = False) -> str:
    path = Path(path)
    if not path.is_file():
        raise TemplateError(f"no such file: {path}")
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise TemplateError(f"{path} is larger than {_MAX_FILE_BYTES // 1024} KB")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise TemplateError(f"{path} is not valid YAML: {type(exc).__name__}") from None
    if not isinstance(data, dict):
        raise TemplateError(f"{path} is not a template (not a mapping)")
    if data.get("aicorp_template") != PORTABLE_FORMAT:
        raise TemplateError(f"{path} is not an aicorp template file "
                            f"(expected aicorp_template: {PORTABLE_FORMAT})")
    target = validate_template_name(name if name is not None else str(data.get("name") or ""))
    if _is_builtin(target):
        raise TemplateError(f"{target!r} is a built-in template name; pass --name")
    file_copy = Path(services.settings.home) / "templates" / f"{target}.yaml"
    if not force and (services.store.get_template(target) is not None or file_copy.exists()):
        raise TemplateError(f"template {target!r} already exists; pass --name or --force")
    dropped = [k for k in _SECTION_KEYS if k in data]  # never an outside ceo/tester/hr
    doc, more = _portable_doc({k: v for k, v in data.items() if k not in _SECTION_KEYS},
                              target)
    dropped += more
    base = _builtin_for_domain(doc["domain"])
    saved: dict[str, Any] = {
        "name": target,
        "description": doc["description"],
        # Seat prompts came from outside this home: build_plan_messages shows them to the
        # CEO as untrusted data (the saved_from_run rule).
        "saved_from_run": True,
        "imported": True,
        "domain": doc["domain"],
    }
    if "default_test_command" in doc:
        saved["default_test_command"] = doc["default_test_command"]
    for key in _SECTION_KEYS:
        src = dict(base.get(key) or {})
        sec = {k: src[k] for k in ("name", "team", "budget_share") if k in src}
        sec["system_prompt"] = str(src.get("system_prompt", ""))
        saved[key] = sec
    saved["roles"] = doc["roles"]
    if "rubric" in doc:
        saved["rubric"] = doc["rubric"]
    text = ("# Company template imported from a portable file (secrets scrubbed).\n"
            + yaml.safe_dump(saved, sort_keys=False, allow_unicode=True, width=100))
    file_copy.parent.mkdir(parents=True, exist_ok=True)
    file_copy.write_text(text, encoding="utf-8")
    services.store.save_template(target, text, run_id=TEMPLATES_RUN_ID, actor_id=OWNER)
    services.store.events.emit(
        TEMPLATES_RUN_ID, EventType.TEMPLATE_IMPORTED, OWNER,
        payload={"name": target, "file": path.name, "seats": len(doc["roles"]),
                 "overwrote": bool(force), "dropped_keys": dropped[:50]})
    return target


def _seat_summary(r: Any) -> dict[str, Any] | None:
    """Code-shaped seat fields only (never a prompt) for the library view."""
    if not isinstance(r, dict):
        return None
    vals = {k: str(r.get(k) or "") for k in ("name", "role", "team")}
    if not all(_NAME_RE.match(v) for v in vals.values()):
        return None
    try:
        share = float(r.get("budget_share", 0.0))
    except (TypeError, ValueError):
        share = 0.0
    return {**vals, "budget_share": share, "can_hire": bool(r.get("can_hire", False)),
            "optional": bool(r.get("optional", False))}


def template_library(services: "Services") -> list[dict[str, Any]]:
    """Built-in and saved templates for `aicorp templates` and the UI library:
    [{"name", "builtin", "domain", "roles": [...], "description", "saved_from_run"}]."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def entry(name: str, t: dict[str, Any], builtin: bool, source: str,
              source_run_id: str | None = None) -> dict[str, Any]:
        roles = [s for s in (_seat_summary(r) for r in (t.get("roles") or [])) if s]
        return {"name": name, "builtin": builtin, "source": source,
                "domain": ceo_role.template_domain(t), "roles": roles,
                "description": _text(t.get("description"), 300),
                "saved_from_run": not builtin, "source_run_id": source_run_id}

    for name in ceo_role.builtin_templates():
        try:
            out.append(entry(name, ceo_role.load_template(name), True, "built-in"))
            seen.add(name)
        except (FileNotFoundError, ValueError, yaml.YAMLError):
            continue
    for row in services.store.list_templates():
        name = str(row.get("name") or "")
        if name in seen or not _NAME_RE.match(name):
            continue
        try:
            t = yaml.safe_load(services.store.get_template(name) or "")
        except yaml.YAMLError:
            continue
        if not isinstance(t, dict):
            continue
        run_id = row.get("source_run_id")
        source = "imported" if t.get("imported") or run_id == TEMPLATES_RUN_ID else "saved"
        out.append(entry(name, t, False, source,
                         None if run_id == TEMPLATES_RUN_ID else run_id))
        seen.add(name)
    return out
