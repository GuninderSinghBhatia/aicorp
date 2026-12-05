"""Work modes (docs/superpowers/specs/2026-12-04-work-modes-design.md).

A run is either a project (built in one shot, or in versions with an owner go-ahead
between versions) or a list of tasks. The mode is event-sourced: one `run.mode` event right
after `run.started` (none = a one-shot project, which is every run from before this
change). Versions are stages: `stage.started` events say which version is being built.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

from aicorp.models.events import EventType
from aicorp.models.org import SYSTEM, OrgProposal

if TYPE_CHECKING:
    from aicorp.services import Services

Mode = Literal["project", "tasks"]
Style = Literal["one_shot", "versions"]


class WorkMode(BaseModel):
    mode: Mode = "project"
    style: Style = "one_shot"

    def normalised(self) -> WorkMode:
        """Tasks runs have no style: always one_shot."""
        return self if self.mode == "project" else WorkMode(mode="tasks", style="one_shot")

    @property
    def versions(self) -> bool:
        return self.mode == "project" and self.style == "versions"

    @property
    def tasks(self) -> bool:
        return self.mode == "tasks"


def record_mode(services: Services, run_id: str, wm: WorkMode) -> None:
    """Emit run.mode once (a second call is ignored, so a resumed start cannot change it).
    A one-shot project emits nothing: no run.mode already means that."""
    wm = wm.normalised()
    if wm == WorkMode():
        return
    if services.store.events.query(run_id, types=[EventType.RUN_MODE], limit=1):
        return
    services.store.events.emit(run_id, EventType.RUN_MODE, "owner",
                               payload={"mode": wm.mode, "style": wm.style})


def work_mode(services: Services, run_id: str) -> WorkMode:
    evts = services.store.events.query(run_id, types=[EventType.RUN_MODE], limit=1)
    if not evts:
        return WorkMode()
    p = evts[0].payload
    try:
        return WorkMode(mode=p.get("mode", "project"), style=p.get("style", "one_shot"))
    except ValueError:
        return WorkMode()


def current_stage(services: Services, run_id: str) -> int:
    """0-based index of the version being built (latest stage.started; 0 when none)."""
    evts = services.store.events.query(run_id, types=[EventType.STAGE_STARTED])
    return int(evts[-1].payload.get("index", 0)) if evts else 0


def start_stage(services: Services, run_id: str, index: int, name: str) -> None:
    """Emit stage.started for `index` once (idempotent on resume)."""
    evts = services.store.events.query(run_id, types=[EventType.STAGE_STARTED])
    if any(int(e.payload.get("index", -1)) == index for e in evts):
        return
    services.store.events.emit(run_id, EventType.STAGE_STARTED, SYSTEM,
                               payload={"index": index, "name": name})


def stage_proposal(services: Services, run_id: str) -> OrgProposal:
    """What the tester tests now. Versions: the current version's spec, and the acceptance
    criteria of every version up to it (earlier versions must keep working). Otherwise the
    approved proposal unchanged."""
    proposal = services.store.get_run(run_id).approved_proposal
    if proposal is None:
        raise ValueError(f"run {run_id} has no approved proposal")
    if not proposal.versions or not work_mode(services, run_id).versions:
        return proposal
    i = min(current_stage(services, run_id), len(proposal.versions) - 1)
    v = proposal.versions[i]
    criteria = [c for ver in proposal.versions[: i + 1] for c in ver.acceptance_criteria]
    return proposal.model_copy(update={
        "spec": f"Version {i + 1} of {len(proposal.versions)} ({v.name}): {v.goal}\n\n{v.spec}",
        "acceptance_criteria": criteria,
    })


def version_brief(proposal: OrgProposal, index: int, note: str = "") -> tuple[str, str]:
    """(subject, body) of the CEO's memo for building version `index` (0-based)."""
    v = proposal.versions[index]
    total = len(proposal.versions)
    roadmap = "\n".join(
        f"{'->' if i == index else '  '} v{i + 1} {ver.name}: {ver.goal}"
        for i, ver in enumerate(proposal.versions))
    criteria = "\n".join(f"- {c}" for c in v.acceptance_criteria)
    body = (f"Build version {index + 1} of {total} ({v.name}) now. Build only this version; "
            "keep everything earlier versions do working. When it is finished, call "
            f"declare_done.\n\nRoadmap:\n{roadmap}\n\nVersion {index + 1} spec:\n{v.spec}\n\n"
            f"Acceptance criteria for this version:\n{criteria}\n\n"
            f"Test command: {proposal.test_command}")
    if note.strip():
        body += f"\n\nThe owner's feedback on the last version:\n{note.strip()}"
    return f"Build version {index + 1}: {v.name}", body


# Tools a role gets or loses in a work mode (tools/task_tools.py defines the task tools).
MODE_TOOLS: dict[str, dict[str, list[str]]] = {
    "tasks": {"ceo": ["assign_task", "add_tasks"], "builder": ["task_done"],
              "fixer": ["task_done"]},
}
MODE_DROPPED_TOOLS: dict[str, dict[str, list[str]]] = {
    "tasks": {"ceo": ["declare_done"]},  # done is derived from the task board
}


# Software factory (runtime/factory.py): code assigns tasks and the board decides done.
FACTORY_TOOLS: dict[str, list[str]] = {
    "ceo": ["assign_task", "add_tasks", "answer_question"],
    "builder": ["task_done", "ask_question"], "fixer": ["task_done", "ask_question"],
}
FACTORY_DROPPED_TOOLS: dict[str, list[str]] = {"ceo": ["declare_done"]}


def tools_for_mode(role: str, tools: list[str], wm: WorkMode, *,
                   factory: bool = False) -> list[str]:
    """`tools` with the mode's additions for `role` and without its dropped tools."""
    key = "factory" if factory else wm.mode
    drops = FACTORY_DROPPED_TOOLS if factory else MODE_DROPPED_TOOLS.get(wm.mode, {})
    adds = FACTORY_TOOLS if factory else MODE_TOOLS.get(key, {})
    dropped = set(drops.get(role, []))
    out = [t for t in tools if t not in dropped]
    out += [t for t in adds.get(role, []) if t not in out]
    return out


def review_payload(services: Services, run_id: str, proposal: OrgProposal,
                   index: int) -> dict[str, object]:
    """The version_review interrupt: what was built, how it tested, what comes next."""
    store = services.store
    done = store.events.query(run_id, types=[EventType.RUN_DONE_DECLARED])
    verdicts = store.events.query(run_id, types=[EventType.TEST_VERDICT])
    v = verdicts[-1].payload if verdicts else {}
    checks = v.get("checks") or {}
    nxt = proposal.versions[index + 1] if index + 1 < len(proposal.versions) else None
    return {
        "kind": "version_review",
        "index": index,
        "total": len(proposal.versions),
        "name": proposal.versions[index].name,
        "goal": proposal.versions[index].goal,
        "next_name": nxt.name if nxt else None,
        "next_goal": nxt.goal if nxt else None,
        "summary": str(done[-1].payload.get("summary", "")) if done else "",
        "checks": {str(k): int(c) for k, c in checks.items()},
        "attempt": v.get("attempt"),
    }
