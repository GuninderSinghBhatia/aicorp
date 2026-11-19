"""`aicorp forecast <run_id> [--json]` (V6 S2) and the forecast text the approval screens
print (format_forecast / forecast_lines_for_run)."""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING, Any

from aicorp.economics.forecast import Forecast, forecast_org

if TYPE_CHECKING:
    from aicorp.config import Settings
    from aicorp.services import Services


def format_forecast(forecast: Forecast | dict[str, Any]) -> str:
    """The forecast as a few plain-text lines (seat table, band, cap, basis)."""
    fc = forecast if isinstance(forecast, Forecast) else Forecast.model_validate(forecast)
    lines = ["Cost forecast"]
    rows = [(s.name, s.role, s.model, f"{s.expected_calls:g}", f"${s.expected_usd:.4f}")
            for s in fc.seats]
    if rows:
        header = ("seat", "role", "model", "calls", "expected")
        widths = [max(len(header[i]), *(len(r[i]) for r in rows)) for i in range(5)]
        for row in (header, *rows):
            lines.append("  " + "  ".join(
                c.rjust(w) if i >= 3 else c.ljust(w)
                for i, (c, w) in enumerate(zip(row, widths, strict=True))).rstrip())
    lines.append(f"  expected ${fc.expected_usd:.4f}  (band ${fc.low_usd:.4f} .. "
                 f"${fc.high_usd:.4f}; company cap ${fc.cap_usd:.4f})")
    lines.append(f"  basis: {fc.basis}")
    return "\n".join(lines)


def latest_forecast(services: Services, run_id: str) -> Forecast | None:
    from aicorp.models.events import EventType

    events = services.store.events.query(run_id, types=[EventType.ORG_FORECAST])
    return Forecast.model_validate(events[-1].payload) if events else None


def forecast_lines_for_run(services: Services, run_id: str) -> list[str]:
    """For the CLI approval screen: the run's org.forecast as lines ([] when none)."""
    try:
        fc = latest_forecast(services, run_id)
    except Exception:  # noqa: BLE001 - the approval screen must never fail on this
        return []
    return format_forecast(fc).splitlines() if fc is not None else []


def _forecast_now(services: Services, run_id: str) -> Forecast | None:
    """No org.forecast event (e.g. a run from before V6): compute one from the latest
    proposal, without emitting anything (this command only reads)."""
    from aicorp.models.events import EventType
    from aicorp.models.org import OrgProposal

    proposed = services.store.events.query(run_id, types=[EventType.ORG_PROPOSED])
    if not proposed:
        return None
    run = services.store.get_run(run_id)
    return forecast_org(services, run, OrgProposal.model_validate(proposed[-1].payload))


def cmd_forecast(args: Any, settings: Settings) -> int:
    from aicorp.runtime.fake_llm import FakeLLM
    from aicorp.services import build_services

    services = build_services(settings, llm=FakeLLM())  # never calls an LLM
    try:
        run = services.store.get_run(args.run_id)  # NotFound -> the CLI exits 2
        fc = latest_forecast(services, run.id)
        source = "org.forecast event"
        if fc is None:
            fc, source = _forecast_now(services, run.id), "computed now"
        if fc is None:
            print(f"run {run.id} has no proposed org chart yet (status: {run.status})",
                  file=sys.stderr)
            return 1
        actual = services.ledger.company_spent(run.id)
        done = run.status in ("finished", "failed", "halted")
        inside = fc.low_usd <= actual <= fc.high_usd
        if getattr(args, "json", False):
            print(json.dumps({"run_id": run.id, "status": run.status, "source": source,
                              "forecast": fc.model_dump(), "actual_usd": round(actual, 6),
                              "inside_band": inside if done else None}, indent=2))
            return 0
        print(f"run_id: {run.id}  (status: {run.status}; {source})")
        print(format_forecast(fc))
        label = "actual" if done else "spent so far"
        line = f"  {label}: ${actual:.4f}"
        if done:
            line += "  (inside the band)" if inside else "  (outside the band)"
        print(line)
        return 0
    finally:
        services.store.close()
