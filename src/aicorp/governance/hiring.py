"""Hiring and retirement. V2 stream S1 Hiring implements governance.contracts.HiringPolicy.
Part C 2.7. Tests first; property tests prove no hire sequence exceeds max_agents,
max_depth or the company cap.

Budgets are carved, never created: a hire moves dollars from the caller to the child and a
retirement moves the unspent part back to the parent, so live allocations plus what retired
agents spent stays constant and the tree can never exceed the company cap.

V2 fix phase (G1):
- A HireRequest is validated: role not ceo/tester/hr ("role_not_allowed"); max_children
  <= limits.max_children_per_agent ("max_children", denied rather than clamped); model ""
  (role default), the caller's model or settings.model_for_role(role)
  ("model_not_allowed"); name stripped, a lowercase ASCII identifier ("bad_name"), not
  reserved and unique case-insensitively in the run ("name_taken").
- The hiring freeze is also enforced live: check() compares the company spend with
  settings.freeze_on_fraction * cap and, when over, sets the freeze itself (freeze.on).
- Depth: the stored depth column is the depth AT HIRE and is never rewritten (HR uses it
  to tell hired agents from org-chart seats). A re-parented subtree sits one level higher,
  so every depth decision here uses effective_depth(), computed from the parent chain;
  agent.reparented records the moved agent's new effective depth (payload new_depth).
- Re-parenting on retirement may push the grandparent above its max_children. That is
  allowed (it is not a hire); the grandparent simply cannot hire again until it is back
  under its limit.
- Retirement refunds budget - spent - the agent's outstanding reservations (an in-flight
  LLM call keeps its hold and settles truthfully against the retired agent; settle is
  never clamped). Whatever that call does not use stays with the retired agent.
"""

from __future__ import annotations

import logging
import re
import threading

from aicorp.bus.contracts import Store
from aicorp.config import Settings
from aicorp.errors import HireDenied, NotFound, ToolDenied
from aicorp.governance.contracts import Ledger
from aicorp.models.memos import Memo
from aicorp.models.org import SYSTEM, AgentSpec, HireRequest
from aicorp.tools.base import CEO_ONLY_TOOLS, with_board_tool

RESERVED_NAMES: frozenset[str] = frozenset({"ceo", "tester", "hr", "owner", "system"})
DISALLOWED_ROLES: frozenset[str] = frozenset({"ceo", "tester", "hr"})
NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")  # used with fullmatch
LAST_MEMOS = 3


class HiringManager:
    def __init__(self, store: Store, ledger: Ledger, settings: Settings) -> None:
        self.store, self.ledger, self.settings = store, ledger, settings
        # V7: called with the retired agent after retire() committed. build_services sets it
        # to "destroy that agent's sandbox" (HR destroys it when an agent is fired or stale).
        self.on_retire = None
        # One lock for check + carve + insert and for retirements, so parallel hires
        # cannot both pass a limit and a retirement cannot interleave with a hire.
        self._lock = threading.RLock()

    # ---- check ---------------------------------------------------------------------
    def check(self, caller: AgentSpec, req: HireRequest) -> None:
        with self._lock:
            self._check(self.store.get_agent(caller.id), req)

    def effective_depth(self, agent: AgentSpec) -> int:
        """Depth from the parent chain (managers above the agent plus the stored depth of
        the chain's root). Unlike the stored column it follows re-parenting."""
        hops, cur, seen = 0, agent, {agent.id}
        while cur.parent_id:
            try:
                parent = self.store.get_agent(cur.parent_id)
            except NotFound:
                break
            if parent.id in seen:  # defensive: a cycle must not hang a hire
                break
            seen.add(parent.id)
            hops, cur = hops + 1, parent
        return hops + cur.depth

    def _check_freeze(self, run_id: str) -> None:
        run = self.store.get_run(run_id)
        if run.hiring_frozen:
            raise HireDenied("hiring_freeze", "hiring_freeze: HR has frozen hiring")
        cap = float(run.company_budget_usd)
        spent = float(self.ledger.company_spent(run_id))
        fraction = self.settings.freeze_on_fraction
        if spent >= fraction * cap:
            # Live check: HR policy only runs between supersteps, so freeze now (freeze.on).
            reason = f"company spend ${spent:.4f} >= {fraction:.0%} of cap ${cap:.4f}"
            hr = next((a for a in self.store.list_agents(run_id) if a.role == "hr"), None)
            self.store.set_hiring_frozen(run_id, True, actor_id=hr.id if hr else SYSTEM,
                                         reason=reason)
            raise HireDenied("hiring_freeze", f"hiring_freeze: {reason}")

    def _check(self, caller: AgentSpec, req: HireRequest) -> None:
        limits = self.settings.limits
        if not caller.can_hire:
            raise HireDenied("cannot_hire", "cannot_hire: you are not allowed to hire")
        children = self.store.children_of(caller.id)
        if len(children) >= caller.max_children:
            raise HireDenied("max_children",
                             f"max_children: you already have {len(children)} of "
                             f"{caller.max_children} reports")
        depth = self.effective_depth(caller) + 1
        if depth > limits.max_depth:
            raise HireDenied("max_depth",
                             f"max_depth: a hire would sit at depth {depth}, "
                             f"limit {limits.max_depth}")
        live = [a for a in self.store.list_agents(caller.run_id) if a.status != "retired"]
        if len(live) >= limits.max_agents:
            raise HireDenied("max_agents",
                             f"max_agents: the company already has {len(live)} of "
                             f"{limits.max_agents} agents")
        self._check_freeze(caller.run_id)
        allowed = self.ledger.agent_remaining(caller) * (1 - self.settings.hire_reserve_fraction)
        if req.budget_usd > allowed:
            raise HireDenied("budget",
                             f"budget: ${req.budget_usd:.4f} exceeds the ${max(allowed, 0):.4f} "
                             "you may hand out (you keep a reserve)")
        bad = sorted((set(req.tools) - set(caller.tools)) | (set(req.tools) & CEO_ONLY_TOOLS))
        if bad:
            raise HireDenied("tools_not_subset",
                             f"tools_not_subset: you cannot grant {', '.join(bad)}")
        role = req.role.strip()
        if role.lower() in DISALLOWED_ROLES:
            raise HireDenied("role_not_allowed",
                             f"role_not_allowed: you cannot hire a {role!r}")
        if req.max_children > limits.max_children_per_agent:
            raise HireDenied("max_children",
                             f"max_children: a hire may have at most "
                             f"{limits.max_children_per_agent} reports")
        if req.model and req.model not in {caller.model, self.settings.model_for_role(role)}:
            raise HireDenied("model_not_allowed",
                             f"model_not_allowed: use your own model ({caller.model}) or "
                             "leave model empty for the role default")
        name = req.name.strip()
        low = name.lower()
        if low in RESERVED_NAMES or low.startswith("team:"):
            raise HireDenied("name_taken", f"name_taken: {name!r} is reserved")
        if not NAME_RE.fullmatch(name):
            raise HireDenied("bad_name",
                             f"bad_name: {name!r} must be lowercase letters, digits, '_' or "
                             "'-', start with a letter and be at most 32 characters")
        if any(a.name.strip().lower() == low for a in self.store.list_agents(caller.run_id)):
            raise HireDenied("name_taken", f"name_taken: {name!r} is taken")

    # ---- hire ----------------------------------------------------------------------
    def hire(self, caller: AgentSpec, req: HireRequest) -> AgentSpec:
        with self._lock:
            caller = self.store.get_agent(caller.id)
            self._check(caller, req)
            name, role = req.name.strip(), req.role.strip()
            self.store.set_agent_budget(caller.id, caller.budget_usd - req.budget_usd,
                                        actor_id=caller.id, reason=f"hire {name}")
            child = AgentSpec(
                run_id=caller.run_id, name=name, role=role,
                team=req.team or caller.team, parent_id=caller.id, reports_to=caller.id,
                system_prompt=req.system_prompt, tools=with_board_tool(list(req.tools)),
                model=req.model or self.settings.model_for_role(role),
                budget_usd=req.budget_usd, can_hire=req.can_hire,
                max_children=req.max_children, depth=self.effective_depth(caller) + 1,
            )
            try:
                child = self.store.add_agent(child, actor_id=caller.id)
            except Exception:
                self.store.set_agent_budget(caller.id, caller.budget_usd, actor_id=caller.id,
                                            reason=f"hire {name} failed: refund")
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
            # 3. Refund the unspent budget to the parent (budget.allocated on both). An
            #    in-flight LLM call keeps its reservation so it can settle truthfully.
            agent_reserved = getattr(self.ledger, "agent_reserved", None)
            held = float(agent_reserved(agent.id)) if callable(agent_reserved) else 0.0
            unspent = agent.budget_usd - self.store.agent_spent(agent.id) - held
            if parent is not None and unspent > 0:
                retired = self.store.set_agent_budget(
                    agent.id, agent.budget_usd - unspent, actor_id=actor_id,
                    reason=f"retired: ${unspent:.4f} refunded to {parent.name}")
                self.store.set_agent_budget(
                    parent.id, self.store.get_agent(parent.id).budget_usd + unspent,
                    actor_id=actor_id, reason=f"refund from retired {agent.name}")
            # 4. Re-parent children to the retired agent's parent (agent.reparented, with
            #    the moved agent's new effective depth). This may exceed the parent's
            #    max_children: re-parenting is not a hire.
            new_depth = self.effective_depth(parent) + 1 if parent is not None else 0
            for child in children:
                self.store.set_agent_parent(child.id, agent.parent_id,
                                            reports_to=agent.reports_to,
                                            actor_id=actor_id, reason=f"{agent.name} retired",
                                            new_depth=new_depth)
            # 5. Task board: open tasks move to the manager (task.updated), so the board
            #    never shows work owned by someone who left.
            from aicorp.bus import board

            board.reassign_open(self.store, agent, actor_id=actor_id, reason="retired")
        self._after_retire(agent)
        return retired

    def _after_retire(self, agent: AgentSpec) -> None:
        cb = getattr(self, "on_retire", None)
        if cb is None:
            return
        try:
            cb(agent)
        except Exception:  # noqa: BLE001 - cleanup must never undo a retirement
            logging.getLogger(__name__).warning(
                "on_retire hook failed for %s", agent.name, exc_info=True)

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
