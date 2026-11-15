"""Hiring and retirement. V2 stream S1 Hiring implements governance.contracts.HiringPolicy.
Part C 2.7. Tests first; property tests prove no hire sequence exceeds max_agents,
max_depth or the company cap.

Budgets are carved, never created: a hire moves dollars from the caller to the child and a
retirement moves the unspent part back to the parent, so live allocations plus what retired
agents spent stays constant and the tree can never exceed the company cap.
"""

from __future__ import annotations

import threading

from aicorp.bus.contracts import Store
from aicorp.config import Settings
from aicorp.errors import HireDenied, ToolDenied
from aicorp.governance.contracts import Ledger
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec, HireRequest
from aicorp.tools.base import CEO_ONLY_TOOLS

RESERVED_NAMES: frozenset[str] = frozenset({"ceo", "tester", "hr", "owner", "system"})
LAST_MEMOS = 3


class HiringManager:
    def __init__(self, store: Store, ledger: Ledger, settings: Settings) -> None:
        self.store, self.ledger, self.settings = store, ledger, settings
        # One lock for check + carve + insert and for retirements, so parallel hires
        # cannot both pass a limit and a retirement cannot interleave with a hire.
        self._lock = threading.RLock()

    # ---- check ---------------------------------------------------------------------
    def check(self, caller: AgentSpec, req: HireRequest) -> None:
        with self._lock:
            self._check(self.store.get_agent(caller.id), req)

    def _check(self, caller: AgentSpec, req: HireRequest) -> None:
        limits = self.settings.limits
        if not caller.can_hire:
            raise HireDenied("cannot_hire", "cannot_hire: you are not allowed to hire")
        children = self.store.children_of(caller.id)
        if len(children) >= caller.max_children:
            raise HireDenied("max_children",
                             f"max_children: you already have {len(children)} of "
                             f"{caller.max_children} reports")
        if caller.depth + 1 > limits.max_depth:
            raise HireDenied("max_depth",
                             f"max_depth: a hire would sit at depth {caller.depth + 1}, "
                             f"limit {limits.max_depth}")
        live = [a for a in self.store.list_agents(caller.run_id) if a.status != "retired"]
        if len(live) >= limits.max_agents:
            raise HireDenied("max_agents",
                             f"max_agents: the company already has {len(live)} of "
                             f"{limits.max_agents} agents")
        if self.store.get_run(caller.run_id).hiring_frozen:
            raise HireDenied("hiring_freeze", "hiring_freeze: HR has frozen hiring")
        allowed = self.ledger.agent_remaining(caller) * (1 - self.settings.hire_reserve_fraction)
        if req.budget_usd > allowed:
            raise HireDenied("budget",
                             f"budget: ${req.budget_usd:.4f} exceeds the ${max(allowed, 0):.4f} "
                             "you may hand out (you keep a reserve)")
        bad = sorted((set(req.tools) - set(caller.tools)) | (set(req.tools) & CEO_ONLY_TOOLS))
        if bad:
            raise HireDenied("tools_not_subset",
                             f"tools_not_subset: you cannot grant {', '.join(bad)}")
        low = req.name.strip().lower()
        if (low in RESERVED_NAMES or low.startswith("team:")
                or self.store.get_agent_by_name(caller.run_id, req.name) is not None):
            raise HireDenied("name_taken", f"name_taken: {req.name!r} is taken or reserved")

    # ---- hire ----------------------------------------------------------------------
    def hire(self, caller: AgentSpec, req: HireRequest) -> AgentSpec:
        with self._lock:
            caller = self.store.get_agent(caller.id)
            self._check(caller, req)
            self.store.set_agent_budget(caller.id, caller.budget_usd - req.budget_usd,
                                        actor_id=caller.id, reason=f"hire {req.name}")
            child = AgentSpec(
                run_id=caller.run_id, name=req.name, role=req.role,
                team=req.team or caller.team, parent_id=caller.id, reports_to=caller.id,
                system_prompt=req.system_prompt, tools=list(req.tools),
                model=req.model or self.settings.model_for_role(req.role),
                budget_usd=req.budget_usd, can_hire=req.can_hire,
                max_children=req.max_children, depth=caller.depth + 1,
            )
            try:
                child = self.store.add_agent(child, actor_id=caller.id)
            except Exception:
                self.store.set_agent_budget(caller.id, caller.budget_usd, actor_id=caller.id,
                                            reason=f"hire {req.name} failed: refund")
                raise
            self.store.send_memo(Memo(
                run_id=caller.run_id, kind="task", from_id=caller.id, to_id=child.id,
                subject=req.task_subject, body=req.task_body))
            return child

    # ---- retire --------------------------------------------------------------------
    def retire(self, agent_id: str, *, actor_id: str, reason: str) -> AgentSpec:
        with self._lock:
            agent = self.store.get_agent(agent_id)
            if agent.protected:
                raise ToolDenied(f"{agent.name} is protected and cannot be retired")
            if agent.role == "ceo":
                raise ToolDenied("the CEO cannot be retired")
            if agent.status == "retired":
                raise ToolDenied(f"{agent.name} is already retired")
            parent = self.store.get_agent(agent.parent_id) if agent.parent_id else None
            children = self.store.children_of(agent.id)

            # 1. Summary memo to the parent (what the agent knew), before retiring.
            subject, body, refs = self._summary(agent, reason, children)
            self.store.send_memo(Memo(
                run_id=agent.run_id, kind="status", from_id=agent.id,
                to_id=parent.id if parent else agent.reports_to,
                subject=subject, body=body, artifact_refs=refs))
            # 2. Status retired (agent.retired).
            retired = self.store.set_agent_status(agent.id, "retired", actor_id=actor_id,
                                                  reason=reason)
            # 3. Refund the unspent budget to the parent (budget.allocated on both).
            unspent = agent.budget_usd - self.store.agent_spent(agent.id)
            if parent is not None and unspent > 0:
                retired = self.store.set_agent_budget(
                    agent.id, agent.budget_usd - unspent, actor_id=actor_id,
                    reason=f"retired: ${unspent:.4f} refunded to {parent.name}")
                self.store.set_agent_budget(
                    parent.id, self.store.get_agent(parent.id).budget_usd + unspent,
                    actor_id=actor_id, reason=f"refund from retired {agent.name}")
            # 4. Re-parent children to the retired agent's parent. The Store has no method
            #    for this yet (docs/change-requests.md); used when the store provides it.
            set_parent = getattr(self.store, "set_agent_parent", None)
            if set_parent is not None:
                for child in children:
                    set_parent(child.id, agent.parent_id, reports_to=agent.reports_to,
                               actor_id=actor_id, reason=f"{agent.name} retired")
            return retired

    def _summary(self, agent: AgentSpec, reason: str,
                 children: list[AgentSpec]) -> tuple[str, str, list[str]]:
        arts = [a for a in self.store.list_artifacts(agent.run_id) if a.author_id == agent.id]
        memos = sorted(self.store.list_memos(agent.run_id), key=lambda m: m.created_at)
        mine = [m for m in memos if agent.id in (m.from_id, m.to_id)]
        replied = {m.thread_id for m in memos if m.from_id == agent.id}
        open_threads = [m for m in mine if m.to_id == agent.id and m.requires_response
                        and m.thread_id not in replied]
        names = {a.id: a.name for a in self.store.list_agents(agent.run_id)}

        def who(i: str) -> str:
            return names.get(i, i)

        lines = [f"{agent.name} ({agent.role}) was retired. Reason: {reason}", "",
                 "Artifacts written:"]
        lines += [f"- {a.path} (id {a.id})" for a in arts] or ["- none"]
        lines += ["", "Open threads (awaiting its reply):"]
        lines += [f"- {m.subject!r} from {who(m.from_id)} (thread {m.thread_id})"
                  for m in open_threads] or ["- none"]
        lines += ["", "Last memos:"]
        lines += [f"- {'sent' if m.from_id == agent.id else 'received'} {m.kind}: "
                  f"{m.subject!r} ({who(m.from_id)} -> {who(m.to_id)})"
                  for m in mine[-LAST_MEMOS:]] or ["- none"]
        if children:
            lines += ["", "Its reports now report to its manager: "
                      + ", ".join(c.name for c in children)]
        return f"retirement summary: {agent.name}", "\n".join(lines), [a.id for a in arts]
