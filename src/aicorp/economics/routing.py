"""Per-role model routing tuned from eval data (V6 S2). FROZEN interface (Phase 0).

`aicorp routing suggest` reads stored eval results (and their run ledgers) and proposes a
role -> model table: for each role, the cheapest model whose eval pass rate is within
`max_pass_drop` of the best model seen for that role. `aicorp routing apply` writes it to
<home>/routing.json; Settings.from_env loads that file (when present) into
settings.role_models, below explicit AICORP_MODEL_* env vars.

V6 S2 notes (builder's call, docs/decisions.md "V6 S2"):
- A role's sample is one eval task run in which an agent of that role used that model;
  the run's pass/fail counts for every role in it (the eval set has no per-role grade).
- "Cheapest" = lowest mean dollars that role spent per task run (ledger), ties broken by
  the price table, then by name.
- Results from the scripted fake model are ignored: they say nothing about real models,
  and writing "fake:scripted" into routing.json would break real runs.
- `apply` is a state change, so it emits an event. There is no routing event type, so it
  is a tool.call (payload tool "routing_apply") on the pseudo-run "routing", as the V2
  eval runner did before eval.hidden_tests existed (change request filed).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from aicorp.config import Settings
    from aicorp.services import Services

ROUTING_RUN_ID = "routing"  # pseudo-run id for routing events
_EPS = 1e-9


class RoleChoice(BaseModel):
    role: str
    model: str
    pass_rate: float | None = None
    mean_usd: float | None = None
    samples: int = 0
    reason: str = ""


class RoutingTable(BaseModel):
    choices: list[RoleChoice] = Field(default_factory=list)
    created_at: str = ""
    source: str = ""  # e.g. "eval runs 01ABC.., 01DEF.."

    def role_models(self) -> dict[str, str]:
        return {c.role: c.model for c in self.choices}


def routing_path(settings: Settings) -> Path:
    return settings.home / "routing.json"


def suggest_routing(services: Services, *, max_pass_drop: float = 0.05) -> RoutingTable:
    from aicorp.config import FAKE_MODEL

    store = services.store
    # (role, model) -> [(passed, usd)]
    samples: dict[tuple[str, str], list[tuple[bool, float]]] = defaultdict(list)
    eval_runs: set[str] = set()
    for result in store.list_eval_results():
        if not result.run_id:
            continue
        try:
            agents = store.list_agents(result.run_id)
            spend = store.spend_by_agent(result.run_id)
        except Exception:  # noqa: BLE001 - a missing run is skipped, not fatal
            continue
        per_role: dict[tuple[str, str], float] = defaultdict(float)
        for a in agents:
            if a.model == FAKE_MODEL:
                continue
            per_role[(a.role, a.model)] += spend.get(a.id, 0.0)
        for key, usd in per_role.items():
            samples[key].append((result.passed, usd))
            eval_runs.add(result.eval_run_id)

    by_role: dict[str, list[RoleChoice]] = defaultdict(list)
    for (role, model), rows in samples.items():
        by_role[role].append(RoleChoice(
            role=role, model=model, samples=len(rows),
            pass_rate=round(sum(p for p, _ in rows) / len(rows), 6),
            mean_usd=round(sum(u for _, u in rows) / len(rows), 6)))

    def price(model: str) -> float:
        p = services.settings.price_for(model)
        return p.input_per_mtok + p.output_per_mtok

    choices: list[RoleChoice] = []
    for role in sorted(by_role):
        options = by_role[role]
        if len(options) == 1:
            only = options[0]
            choices.append(only.model_copy(update={
                "reason": f"only one model observed ({only.model}); kept"}))
            continue
        best = max(o.pass_rate or 0.0 for o in options)
        ok = [o for o in options if (o.pass_rate or 0.0) >= best - max_pass_drop - _EPS]
        pick = min(ok, key=lambda o: (o.mean_usd or 0.0, price(o.model), o.model))
        choices.append(pick.model_copy(update={"reason": (
            f"cheapest of {len(ok)} of {len(options)} models within {max_pass_drop:.0%} of "
            f"the best pass rate ({best:.0%})")}))
    runs = sorted(eval_runs)
    source = "eval runs " + ", ".join(runs[:5]) + (f" (+{len(runs) - 5} more)"
                                                   if len(runs) > 5 else "")
    return RoutingTable(choices=choices, created_at=datetime.now(UTC).isoformat(),
                        source=source if runs else "no eval data")


def save_routing(settings: Settings, table: RoutingTable) -> Path:
    """Write <home>/routing.json atomically (temp file + replace)."""
    path = routing_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".routing-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(table.model_dump_json(indent=2) + "\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def load_routing(settings: Settings) -> RoutingTable | None:
    """The saved table, or None when there is none (or it is unreadable)."""
    path = routing_path(settings)
    try:
        return RoutingTable.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def format_table(table: RoutingTable) -> str:
    if not table.choices:
        return "  (no roles)"
    rows = [(c.role, c.model, "-" if c.pass_rate is None else f"{c.pass_rate:.0%}",
             "-" if c.mean_usd is None else f"${c.mean_usd:.4f}", str(c.samples), c.reason)
            for c in table.choices]
    header = ("role", "model", "pass", "mean $", "n", "why")
    widths = [max(len(header[i]), *(len(r[i]) for r in rows)) for i in range(5)]
    out = []
    for row in (header, *rows):
        cells = [c.ljust(w) if i < 2 else c.rjust(w)
                 for i, (c, w) in enumerate(zip(row[:5], widths, strict=True))]
        out.append("  " + "  ".join(cells) + "  " + row[5])
    return "\n".join(line.rstrip() for line in out)


def cmd_routing(args: Any, settings: Settings) -> int:
    """`aicorp routing [show|suggest|apply]`."""
    action = getattr(args, "action", None) or "show"
    if action == "show":
        table = load_routing(settings)
        if table is None:
            print(f"No routing table ({routing_path(settings)}). "
                  "Build one from eval results with: aicorp routing suggest")
            return 0
        print(f"Routing table {routing_path(settings)} ({table.created_at}; {table.source})")
        print(format_table(table))
        print("Explicit AICORP_MODEL_STRONG / AICORP_MODEL_CHEAP env vars override it.")
        return 0

    from aicorp.models.events import EventType
    from aicorp.models.org import OWNER
    from aicorp.runtime.fake_llm import FakeLLM
    from aicorp.services import build_services

    drop = float(getattr(args, "max_pass_drop", 0.05))
    services = build_services(settings, llm=FakeLLM())  # reads the store; no LLM call
    try:
        table = suggest_routing(services, max_pass_drop=drop)
        if not table.choices:
            print("No eval results with real models to tune routing from. "
                  "Run `aicorp eval` with a real model first.",
                  file=sys.stderr if action == "apply" else sys.stdout)
            return 1 if action == "apply" else 0
        print(f"Suggested routing (max pass-rate drop {drop:.0%}; {table.source})")
        print(format_table(table))
        if action == "suggest":
            print("Write it with: aicorp routing apply")
            return 0
        path = save_routing(settings, table)
        services.store.events.emit(
            ROUTING_RUN_ID, EventType.TOOL_CALL, OWNER,
            payload={"tool": "routing_apply", "path": str(path),
                     "role_models": table.role_models(), "max_pass_drop": drop,
                     "source": table.source})
        print(f"Wrote {path}. New runs use it (explicit AICORP_MODEL_* env vars still win).")
        return 0
    finally:
        services.store.close()
