"""Tracing hooks (V5). FROZEN signatures (Phase 0); S3 implements with OpenTelemetry.

Call sites already wired by the Lead: runtime/agent_turn.py wraps each turn in
span("agent_turn", run_id=, agent_id=, agent_name=, role=); runtime/llm.py governed_call wraps
each call in span("llm.call", run_id=, agent_id=, model=) and calls after_llm_call once the
call settled. setup(settings) is called once by build_services. One trace per run: S3
derives a deterministic trace id from run_id. Exporter per settings.otel_exporter.
Every function here must be cheap when tracing is off and must never raise into callers.

Implementation notes (S3):
- One private TracerProvider (never the OTel global one, so nothing else in the process is
  affected). Off ("none") = no provider: span() is a bare `yield`.
- Trace id = first 128 bits of sha256("aicorp-trace:" + run_id); the run's root span id =
  the next 64 bits. Every span whose parent is not already in the run's trace hangs under
  that root (agent turns run in worker threads with no current OTel context), so one run
  is one trace however its turns are scheduled. on_run_end() exports the root span "run"
  itself (start = the run's creation time) once the Lead wires it (docs/change-requests.md).
- Exporters: "console" (stderr, so CLI stdout stays clean), "otlp" (only when
  opentelemetry-exporter-otlp is importable; otherwise one warning and tracing stays off).
- after_llm_call: token / cost attributes on the current llm.call span, and ONE
  alert.raised event per run once spend passes settings.spend_alert_fraction of the cap.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aicorp.config import Settings
    from aicorp.models.org import AgentSpec
    from aicorp.services import Services

_log = logging.getLogger(__name__)

TRACER_NAME = "aicorp"
EXPORTERS = ("none", "console", "otlp")

_lock = threading.Lock()
_tracer: Any = None  # opentelemetry Tracer, or None when tracing is off
_provider: Any = None
_mode = "none"
_pinned = False  # install_exporter() (tests) wins over setup()
_warned: set[str] = set()
_alerted: set[tuple[str, str]] = set()  # (run_id, kind) already alerted in this process


# ---- ids ------------------------------------------------------------------------------


def trace_id_for(run_id: str) -> int:
    """Deterministic 128-bit OTel trace id for a run (never 0)."""
    digest = hashlib.sha256(f"aicorp-trace:{run_id}".encode()).digest()
    return int.from_bytes(digest[:16], "big") or 1


def root_span_id_for(run_id: str) -> int:
    """Deterministic 64-bit span id of the run's root span (never 0)."""
    digest = hashlib.sha256(f"aicorp-trace:{run_id}".encode()).digest()
    return int.from_bytes(digest[16:24], "big") or 1


def trace_id_hex(run_id: str) -> str:
    return f"{trace_id_for(run_id):032x}"


# ---- setup ----------------------------------------------------------------------------


def _warn_once(key: str, msg: str, *args: Any, run_id: str | None = None) -> None:
    if key in _warned:
        return
    _warned.add(key)
    _log.warning(msg, *args, extra={"run_id": run_id} if run_id else None)


def _make_exporter(mode: str) -> Any:
    if mode == "console":
        from opentelemetry.sdk.trace.export import ConsoleSpanExporter

        return ConsoleSpanExporter(out=sys.stderr)
    if mode == "otlp":
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (  # type: ignore[import-not-found]
                OTLPSpanExporter,
            )
        except ImportError:
            try:
                from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (  # type: ignore[import-not-found]
                    OTLPSpanExporter,
                )
            except ImportError:
                _warn_once("otlp-missing", "otel_exporter=otlp but opentelemetry-exporter-otlp "
                           "is not installed; tracing is off")
                return None
        return OTLPSpanExporter()  # endpoint from OTEL_EXPORTER_OTLP_ENDPOINT
    if mode != "none":
        _warn_once(f"mode-{mode}", "unknown otel_exporter %r (expected one of %s); tracing is off",
                   mode, ", ".join(EXPORTERS))
    return None


def _make_id_generator() -> Any:
    """Random ids, except the root span of a run, which on_run_end creates with the
    deterministic root ids (thread-local override). Built lazily: importing this module
    must stay cheap when tracing is off."""
    from opentelemetry.sdk.trace.id_generator import RandomIdGenerator

    class RunIdGenerator(RandomIdGenerator):
        def __init__(self) -> None:
            self._local = threading.local()

        def force(self, trace_id: int | None, span_id: int | None) -> None:
            self._local.ids = (trace_id, span_id) if trace_id else None

        def generate_span_id(self) -> int:
            ids = getattr(self._local, "ids", None)
            return ids[1] if ids else super().generate_span_id()

        def generate_trace_id(self) -> int:
            ids = getattr(self._local, "ids", None)
            return ids[0] if ids else super().generate_trace_id()

    return RunIdGenerator()


_ids: Any = None


def _install(exporter: Any, *, batch: bool) -> None:
    """Replace the provider (caller holds _lock)."""
    global _tracer, _provider, _ids
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    _shutdown()
    _ids = _make_id_generator()
    provider = TracerProvider(resource=Resource.create({"service.name": "aicorp"}),
                              id_generator=_ids)
    processor = BatchSpanProcessor(exporter) if batch else SimpleSpanProcessor(exporter)
    provider.add_span_processor(processor)
    _provider = provider
    _tracer = provider.get_tracer(TRACER_NAME)


def _shutdown() -> None:
    global _tracer, _provider
    provider, _tracer, _provider = _provider, None, None
    if provider is not None:
        with contextlib.suppress(Exception):
            provider.shutdown()


def setup(settings: Settings) -> None:
    """Configure the exporter from settings.otel_exporter. Idempotent: called by every
    build_services; a call with the mode already active keeps the current provider."""
    global _mode
    try:
        mode = (getattr(settings, "otel_exporter", "none") or "none").strip().lower()
        with _lock:
            if _pinned or mode == _mode:
                return
            exporter = _make_exporter(mode)
            if exporter is None:
                _shutdown()
                _mode = mode
                return
            _install(exporter, batch=(mode == "otlp"))
            _mode = mode
            _log.info("tracing on (exporter=%s)", mode)
    except Exception as exc:  # noqa: BLE001 - tracing must never break the app
        _warn_once("setup", "tracing setup failed (%s); tracing is off", type(exc).__name__)


def install_exporter(exporter: Any) -> None:
    """Tests and embedding code: send spans to `exporter` (e.g. InMemorySpanExporter)
    synchronously. Pins it: later setup() calls leave it in place until reset()."""
    global _pinned, _mode
    with _lock:
        _install(exporter, batch=False)
        _pinned = True
        _mode = "custom"


def reset() -> None:
    """Turn tracing off and forget pins and once-only state (tests)."""
    global _pinned, _mode
    with _lock:
        _shutdown()
        _pinned = False
        _mode = "none"
        _alerted.clear()


def enabled() -> bool:
    return _tracer is not None


def force_flush() -> None:
    with contextlib.suppress(Exception):
        if _provider is not None:
            _provider.force_flush()


# ---- spans ----------------------------------------------------------------------------


def _run_context(run_id: str) -> Any:
    """Parent context for a span of this run: the current span when it already belongs to
    the run's trace, else the run's (remote) root span."""
    from opentelemetry import trace
    from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

    tid = trace_id_for(run_id)
    current = trace.get_current_span().get_span_context()
    if current.is_valid and current.trace_id == tid:
        return None  # inherit the current context
    root = SpanContext(trace_id=tid, span_id=root_span_id_for(run_id), is_remote=True,
                       trace_flags=TraceFlags(TraceFlags.SAMPLED))
    return trace.set_span_in_context(NonRecordingSpan(root))


def _attrs(attributes: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in attributes.items():
        if value is None:
            continue
        if not isinstance(value, (str, bool, int, float)):
            value = str(value)
        out[f"aicorp.{key}"] = value
    return out


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[None]:
    tracer = _tracer
    if tracer is None:
        yield None
        return
    cm: Any = None
    otel_span: Any = None
    try:
        run_id = attributes.get("run_id")
        ctx = _run_context(str(run_id)) if run_id else None
        cm = tracer.start_as_current_span(name, context=ctx, attributes=_attrs(attributes),
                                          record_exception=False, set_status_on_exception=False)
        otel_span = cm.__enter__()
    except Exception as exc:  # noqa: BLE001
        cm = None
        _warn_once("span", "could not start span %s (%s)", name, type(exc).__name__,
                   run_id=str(attributes.get("run_id") or "") or None)
    if cm is None:
        yield None
        return
    try:
        yield None
    except BaseException as exc:
        with contextlib.suppress(Exception):
            from opentelemetry.trace import Status, StatusCode

            otel_span.set_attribute("aicorp.outcome", type(exc).__name__)
            otel_span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
        _exit(cm, exc)
        raise
    else:
        _exit(cm, None)


def _exit(cm: Any, exc: BaseException | None) -> None:
    with contextlib.suppress(Exception):
        if exc is None:
            cm.__exit__(None, None, None)
        else:
            cm.__exit__(type(exc), exc, exc.__traceback__)


def on_run_end(services: Services, run_id: str, *, status: str,
               reason: str | None = None) -> None:
    """Run end hook, called by runtime.run_ops.end_run.
    Exports the run's root span and, for a failed or halted run, emits ONE alert.raised
    (kind "run_failed"). Never raises."""
    try:
        # An owner rejecting the org is a decision, not a failure: no alert.
        if status in ("failed", "halted") and reason != "rejected_by_owner":
            _alert_once(services, run_id, "run_failed", {
                "kind": "run_failed", "status": status, "reason": reason or "",
                "message": f"run {status}: {reason or 'no reason given'}"})
        if _tracer is not None:
            _export_root(services, run_id, status, reason)
    except Exception as exc:  # noqa: BLE001
        _warn_once("run_end", "run end hook failed (%s)", type(exc).__name__, run_id=run_id)


def _export_root(services: Services, run_id: str, status: str, reason: str | None) -> None:
    from opentelemetry.trace import Status, StatusCode

    run = services.store.get_run(run_id)
    start = _ns(run.created_at)
    ids = _ids
    if ids is None or _tracer is None:
        return
    ids.force(trace_id_for(run_id), root_span_id_for(run_id))
    try:
        from opentelemetry import context as otel_context

        root = _tracer.start_span("run", context=otel_context.Context(), start_time=start,
                                  attributes=_attrs({"run_id": run_id, "goal": run.goal[:200],
                                                     "template": run.template,
                                                     "status": status, "reason": reason,
                                                     "budget_usd": run.company_budget_usd}))
    finally:
        ids.force(None, None)
    if status != "finished":
        root.set_status(Status(StatusCode.ERROR, reason or status))
    root.end()


def _ns(ts: datetime) -> int:
    return int(ts.timestamp() * 1_000_000_000)


# ---- metrics and alerts ---------------------------------------------------------------


def after_llm_call(services: Services, agent: AgentSpec, *, model: str, tokens_in: int,
                   tokens_out: int, cost_usd: float, error: str | None = None) -> None:
    """Metrics + alerts hook (S3: per agent/team/run counters; when run spend passes
    settings.spend_alert_fraction of its cap, emit ONE alert.raised event per run)."""
    try:
        if _tracer is not None:
            _annotate_llm_span(agent, model, tokens_in, tokens_out, cost_usd, error)
        _maybe_spend_alert(services, agent)
    except Exception as exc:  # noqa: BLE001 - never raise into governed_call
        _warn_once("after_llm_call", "after_llm_call failed (%s)", type(exc).__name__,
                   run_id=getattr(agent, "run_id", None))


def _annotate_llm_span(agent: AgentSpec, model: str, tokens_in: int, tokens_out: int,
                       cost_usd: float, error: str | None) -> None:
    from opentelemetry import trace

    current = trace.get_current_span()
    if not current.is_recording():
        return
    current.set_attributes(_attrs({
        "agent_name": agent.name, "role": agent.role, "team": agent.team,
        "model_answered": model, "tokens_in": int(tokens_in), "tokens_out": int(tokens_out),
        "cost_usd": float(cost_usd)}))
    if error:
        from opentelemetry.trace import Status, StatusCode

        current.set_attribute("aicorp.error", error)
        current.set_status(Status(StatusCode.ERROR, error))


def _maybe_spend_alert(services: Services, agent: AgentSpec) -> None:
    run_id = agent.run_id
    if (run_id, "spend") in _alerted:  # cheap path: already alerted in this process
        return
    fraction = float(services.settings.spend_alert_fraction)
    cap = float(services.store.get_run(run_id).company_budget_usd)
    if cap <= 0:
        return
    spent = float(services.ledger.company_spent(run_id))
    if spent < fraction * cap:
        return
    _alert_once(services, run_id, "spend", {
        "kind": "spend", "spent_usd": spent, "cap_usd": cap, "fraction": fraction,
        "agent_id": agent.id, "agent_name": agent.name,
        "message": f"run spend ${spent:.4f} passed {fraction:.0%} of the ${cap:.2f} cap"})


def _alert_once(services: Services, run_id: str, kind: str, payload: dict[str, Any]) -> None:
    from aicorp.models.events import EventType
    from aicorp.models.org import SYSTEM

    with _lock:
        if (run_id, kind) in _alerted:
            return
        _alerted.add((run_id, kind))
    # The event log is the truth: another process (a resumed run) may have alerted already.
    for e in services.store.events.query(run_id, types=[EventType.ALERT_RAISED]):
        if e.payload.get("kind") == kind:
            return
    services.store.events.emit(run_id, EventType.ALERT_RAISED, SYSTEM, payload=payload)
    _log.warning("alert (%s): %s", kind, payload.get("message", ""), extra={"run_id": run_id})
