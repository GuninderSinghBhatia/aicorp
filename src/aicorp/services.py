"""Service container wiring every component. FROZEN CONTRACT (Phase 0).

Everything that needs another component receives `Services`. Tests build one with fakes.
"""

from __future__ import annotations

from dataclasses import dataclass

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


def build_services(settings: Settings, llm: LLMClient | None = None) -> Services:
    """Real wiring: store (SQLite, or Postgres with settings.database_url; bus/factory.py), budget ledger, gate, kill switch, tool registry and
    workspaces under settings.home. llm=None -> LangChainLLM (real providers)."""
    from aicorp.bus.factory import open_store
    from aicorp.governance.gate import GovernanceGate
    from aicorp.governance.hiring import HiringManager
    from aicorp.governance.killswitch import DbKillSwitch
    from aicorp.governance.ledger import BudgetLedger
    from aicorp.observability import tracing
    from aicorp.runtime.llm import make_llm
    from aicorp.tools.registry import build_registry

    settings.ensure_dirs()
    tracing.setup(settings)
    store = open_store(settings)
    killswitch = DbKillSwitch(store)
    ledger = BudgetLedger(store, settings)
    gate = GovernanceGate(store, ledger, killswitch)
    return Services(
        settings=settings,
        store=store,
        ledger=ledger,
        gate=gate,
        killswitch=killswitch,
        llm=llm or make_llm(settings),
        tools=build_registry(),
        workspaces=WorkspaceManager(settings),
        hiring=HiringManager(store, ledger, settings),
        sandboxes=SandboxManager(settings, store),
    )
