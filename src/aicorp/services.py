"""Service container wiring every component. FROZEN CONTRACT (Phase 0).

Everything that needs another component receives `Services`. Tests build one with fakes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from aicorp.bus.contracts import Store
from aicorp.config import Settings
from aicorp.governance.contracts import Gate, HiringPolicy, KillSwitch, Ledger
from aicorp.runtime.llm import LLMClient
from aicorp.tools.base import ToolRegistry
from aicorp.workspace.manager import WorkspaceManager
from aicorp.workspace.sandbox import SandboxManager


@dataclass
class Services:
    settings: Settings
    store: Store
    ledger: Ledger
    gate: Gate
    killswitch: KillSwitch
    llm: LLMClient
    tools: ToolRegistry
    workspaces: WorkspaceManager
    hiring: HiringPolicy | None = None  # V2; build_services always sets it
    sandboxes: SandboxManager | None = None  # V3; None -> subprocess (tests)
    repos: Any = None  # V7: aicorp.repos.manager.RepoManager (None in unit tests)
    backup: Any = None  # aicorp.repos.backup.BackupService (None in unit tests)
    live: Any = None  # cloud stack: bus/live.py Live (NullLive without AICORP_REDIS_URL)


def build_services(settings: Settings, llm: LLMClient | None = None) -> Services:
    """Real wiring: store (SQLite, or Postgres with settings.database_url; bus/factory.py), budget ledger, gate, kill switch, tool registry and
    workspaces under settings.home. llm=None -> LangChainLLM (real providers)."""
    from aicorp.bus.factory import open_store
    from aicorp.governance.gate import GovernanceGate
    from aicorp.governance.hiring import HiringManager
    from aicorp.governance.killswitch import DbKillSwitch
    from aicorp.governance.ledger import BudgetLedger
    from aicorp.observability import tracing
    from aicorp.repos.backup import BackupService
    from aicorp.repos.manager import build_repo_manager
    from aicorp.runtime.llm import make_llm
    from aicorp.tools.registry import build_registry

    settings.ensure_dirs()
    from aicorp.tools.test_runner import set_scratch_root

    set_scratch_root(settings.home / "tmp")  # never an ancestor of a workspace
    tracing.setup(settings)
    store = open_store(settings)
    from aicorp.bus.live import open_live

    live = open_live(settings)
    store.events.live = live  # type: ignore[attr-defined]
    killswitch = DbKillSwitch(store, live=live)
    ledger = BudgetLedger(store, settings)
    gate = GovernanceGate(store, ledger, killswitch)
    client = llm or make_llm(settings)
    _wire_fallback_gate(client, gate, settings)
    sandboxes = SandboxManager(settings, store)
    hiring = HiringManager(store, ledger, settings)
    hiring.on_retire = lambda a: sandboxes.destroy_owner(a.run_id, a.id, "retired")  # V7
    services = Services(
        settings=settings,
        store=store,
        ledger=ledger,
        gate=gate,
        killswitch=killswitch,
        llm=client,
        tools=build_registry(),
        workspaces=WorkspaceManager(settings),
        hiring=hiring,
        sandboxes=sandboxes,
        repos=build_repo_manager(settings, store),
        backup=BackupService(settings, store),
        live=live,
    )
    _wire_file_activity(services)
    return services


def _wire_file_activity(services: Services) -> None:
    """Every workspace commit emits workspace.changed: which files were created, edited
    or deleted, and by whom (docs/local-workspace.md)."""
    from aicorp.workspace.local import record_changes, record_held

    services.workspaces.on_commit = (
        lambda run_id, sha, author: record_changes(services, run_id, sha, author))
    # Deletes that need the owner's OK are asked for (workspace.delete_held).
    services.workspaces.on_delete_held = (
        lambda run_id, paths, author: record_held(services, run_id, paths, author))


def _wire_fallback_gate(client: object, gate: object, settings: Settings) -> None:
    """Give a FallbackLLM anywhere in the client chain (e.g. under the response cache) the
    governance gate, so the fallback attempt is checked like any other LLM call, and make
    settings.fallback_model name its model, so governed_call reserves for it."""
    from aicorp.runtime.llm import FallbackLLM

    seen = 0
    while client is not None and seen < 5:
        if isinstance(client, FallbackLLM) and client.before_fallback is None:
            client.before_fallback = gate.check  # type: ignore[attr-defined]
        if isinstance(client, FallbackLLM) and not settings.fallback_model:
            settings.fallback_model = client.fallback_model
        client = getattr(client, "inner", None) or getattr(client, "primary", None)
        seen += 1

