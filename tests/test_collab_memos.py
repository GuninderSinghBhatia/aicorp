"""S3 Collaboration (V2): memo routing, team fan-out, thread replies, artifact refs, memo
size and rate limits, read_file by artifact id. In-memory store, real tool registry and
workspace."""

from __future__ import annotations

from typing import Any

import pytest

from aicorp.config import Settings
from aicorp.models.events import EventType
from aicorp.models.memos import Memo
from aicorp.models.org import AgentSpec
from aicorp.models.run import Artifact, Run
from aicorp.services import Services
from aicorp.tools.base import ROLE_TOOLS, ToolContext, ToolResult
from aicorp.tools.memo_tools import MAX_BODY_WORDS, TOO_LONG
from tests.fakes import InMemoryStore
from tests.test_tools import make_services

WORKER_TOOLS = ["send_memo", "read_file", "write_file", "list_files"]


class Org:
    """ceo; engineering: planner, builder, fixer, idle_dev (idle), old_dev (retired);
    qa: qa1; protected tester and hr."""

    def __init__(self, settings: Settings) -> None:
        self.services: Services = make_services(settings)
        self.store: InMemoryStore = self.services.store  # type: ignore[assignment]
        self.run = self.store.create_run(Run(goal="g", company_budget_usd=1.0))
        self.ws = self.services.workspaces.create(self.run.id)
        self.ceo = self.add("ceo", "ceo", "leadership", tools=ROLE_TOOLS["ceo"], parent=None)
        for name in ("planner", "builder", "fixer", "idle_dev", "old_dev"):
            self.add(name, name if name in ("planner", "builder", "fixer") else "intern",
                     "engineering")
        self.add("qa1", "qa", "qa")
        self.add("tester", "tester", "independent", tools=ROLE_TOOLS["tester"], parent=None,
                 protected=True)
        self.add("hr", "hr", "hr", tools=[], parent=None, protected=True)
        self.store.set_agent_status(self.agent("idle_dev").id, "idle", actor_id="hr")
        self.store.set_agent_status(self.agent("old_dev").id, "retired", actor_id="hr")

    def add(self, name: str, role: str, team: str, *, tools: list[str] | None = None,
            parent: str | None = "ceo", protected: bool = False) -> AgentSpec:
        parent_id = self.agent(parent).id if parent else None
        return self.store.add_agent(AgentSpec(
            run_id=self.run.id, name=name, role=role, team=team, parent_id=parent_id,
            reports_to=parent_id or "owner", system_prompt=f"You are {name}.",
            tools=list(tools if tools is not None else WORKER_TOOLS), model="fake:scripted",
            budget_usd=0.1, depth=1 if parent else 0, protected=protected,
        ), actor_id="system")

    def agent(self, name: str) -> AgentSpec:
        a = self.store.get_agent_by_name(self.run.id, name)
        assert a is not None, name
        return a

    def call(self, name: str, tool: str, args: dict[str, Any]) -> ToolResult:
        ctx = ToolContext(services=self.services, run_id=self.run.id, agent=self.agent(name))
        return self.services.tools.execute(ctx, tool, args)

    def memo(self, frm: str, to: str, **kw: Any) -> ToolResult:
        args = {"to": to, "kind": "task", "subject": "s", "body": "b", **kw}
        return self.call(frm, "send_memo", args)

    def inbox(self, name: str) -> list[Memo]:
        return self.store.unread_memos(self.agent(name).id)

    def denied(self) -> list[str]:
        return [e.payload["reason"] for e in
                self.store.events.query(self.run.id, types=[EventType.TOOL_DENIED])]


@pytest.fixture
def org(settings: Settings) -> Org:
    return Org(settings)


# ---- routing by name -------------------------------------------------------------------


def test_memo_by_name_starts_a_thread_and_emits_memo_sent(org: Org) -> None:
    res = org.memo("planner", "builder", kind="question", requires_response=True)
    assert res.ok
    [m] = org.inbox("builder")
    assert m.from_id == org.agent("planner").id and m.kind == "question" and m.requires_response
    assert m.thread_id in res.output and m.id in res.output
    [ev] = org.store.events.query(org.run.id, types=[EventType.MEMO_SENT])
    assert ev.target_id == org.agent("builder").id and ev.payload["thread_id"] == m.thread_id
    # an independent memo starts another thread
    org.memo("planner", "builder")
    assert len({x.thread_id for x in org.inbox("builder")}) == 2


@pytest.mark.parametrize("to,reason", [
    ("nobody", "unknown recipient"), ("planner", "yourself"), ("tester", "protected"),
    ("hr", "protected"), ("old_dev", "retired"),
])
def test_memo_by_name_denials(org: Org, to: str, reason: str) -> None:
    res = org.memo("planner", to)
    assert not res.ok and reason in res.output
    assert reason in org.denied()[-1]
    assert not org.store.list_memos(org.run.id)


def test_memo_to_idle_agent_is_delivered(org: Org) -> None:
    """HR reactivates idle agents that receive memos; the memo itself must get through."""
    assert org.memo("planner", "idle_dev").ok
    assert len(org.inbox("idle_dev")) == 1


def test_any_peer_can_memo_any_peer(org: Org) -> None:
    assert org.memo("qa1", "fixer", kind="review").ok
    assert org.memo("fixer", "ceo", kind="status").ok


# ---- team fan-out ---------------------------------------------------------------------


def test_team_fan_out_reaches_active_unprotected_members_except_sender(org: Org) -> None:
    res = org.memo("planner", "team:engineering", kind="decision", subject="Use base62")
    assert res.ok and "2 memos" in res.output
    memos = org.store.list_memos(org.run.id)
    assert {org.store.get_agent(m.to_id).name for m in memos} == {"builder", "fixer"}
    assert len({m.thread_id for m in memos}) == 1  # one conversation
    assert len(org.store.events.query(org.run.id, types=[EventType.MEMO_SENT])) == 2


def test_team_fan_out_from_outside_the_team(org: Org) -> None:
    assert org.memo("ceo", "team:qa").ok
    assert len(org.inbox("qa1")) == 1


@pytest.mark.parametrize("to", ["team:nope", "team:independent", "team:hr", "team:"])
def test_team_with_nobody_to_reach_is_denied(org: Org, to: str) -> None:
    res = org.memo("planner", to)
    assert not res.ok and "no active members" in res.output
    assert not org.store.list_memos(org.run.id)


def test_team_of_one_excludes_sender(org: Org) -> None:
    res = org.memo("qa1", "team:qa")
    assert not res.ok and "no active members" in res.output


# ---- rate limit -----------------------------------------------------------------------


def test_rate_limit_counts_each_delivered_memo(settings: Settings) -> None:
    settings.max_memos_per_turn = 3
    org = Org(settings)
    assert org.memo("planner", "team:engineering").ok  # 2 delivered
    res = org.memo("planner", "team:engineering")  # would make 4
    assert not res.ok and "memo limit" in res.output
    assert len(org.store.list_memos(org.run.id)) == 2  # refused as a whole
    assert org.memo("planner", "ceo").ok  # exactly 3
    assert not org.memo("planner", "ceo").ok
    org.store.touch_agent(org.agent("planner").id)  # a new turn starts the count again
    assert org.memo("planner", "ceo").ok


# ---- body size ------------------------------------------------------------------------


def test_long_body_denied(org: Org) -> None:
    res = org.memo("planner", "builder", body="word " * (MAX_BODY_WORDS + 1))
    assert not res.ok and TOO_LONG in res.output
    assert not org.store.list_memos(org.run.id)
    assert org.memo("planner", "builder", body="word " * 200).ok


# ---- threads --------------------------------------------------------------------------


def test_reply_in_thread(org: Org) -> None:
    org.memo("builder", "planner", kind="spec_gap", requires_response=True)
    [gap] = org.inbox("planner")
    res = org.memo("planner", "builder", kind="answer", thread_id=gap.thread_id)
    assert res.ok
    [answer] = org.inbox("builder")
    assert answer.thread_id == gap.thread_id and answer.kind == "answer"
    # the original sender keeps posting in the same thread
    assert org.memo("builder", "planner", kind="status", thread_id=gap.thread_id).ok


def test_participant_may_bring_a_new_agent_into_a_thread(org: Org) -> None:
    org.memo("builder", "planner", kind="question")
    tid = org.inbox("planner")[0].thread_id
    assert org.memo("planner", "fixer", kind="task", thread_id=tid).ok
    assert org.inbox("fixer")[0].thread_id == tid
    assert org.memo("fixer", "builder", kind="status", thread_id=tid).ok


def test_unknown_thread_denied(org: Org) -> None:
    res = org.memo("planner", "builder", thread_id="01JUNKJUNKJUNKJUNKJUNKJUNK")
    assert not res.ok and "unknown thread" in res.output


def test_outsider_cannot_post_in_thread(org: Org) -> None:
    org.memo("builder", "planner", kind="question")
    tid = org.inbox("planner")[0].thread_id
    res = org.memo("qa1", "planner", kind="answer", thread_id=tid)
    assert not res.ok and "not part of thread" in res.output


# ---- artifact refs --------------------------------------------------------------------


def test_artifact_id_ref_kept(org: Org) -> None:
    org.call("planner", "write_file", {"path": "SPEC.md", "content": "v1"})
    [art] = org.store.list_artifacts(org.run.id)
    assert org.memo("planner", "builder", artifact_refs=[art.id]).ok
    assert org.inbox("builder")[0].artifact_refs == [art.id]


def test_path_ref_resolves_to_latest_artifact_id(org: Org) -> None:
    org.call("planner", "write_file", {"path": "docs/SPEC.md", "content": "v1"})
    org.call("planner", "write_file", {"path": "docs\\SPEC.md", "content": "v2"})
    first, latest = org.store.list_artifacts(org.run.id)
    res = org.memo("planner", "builder", artifact_refs=["docs/SPEC.md", "./docs/SPEC.md", first.id])
    assert res.ok
    assert org.inbox("builder")[0].artifact_refs == [latest.id, first.id]  # deduplicated


def test_existing_file_without_artifact_kept_as_path(org: Org) -> None:
    org.ws.write_text("out/report.txt", "made by run_shell")  # no artifact row
    assert org.memo("planner", "builder", artifact_refs=["out\\report.txt"]).ok
    assert org.inbox("builder")[0].artifact_refs == ["out/report.txt"]


@pytest.mark.parametrize("ref", ["missing.md", "01JUNKJUNKJUNKJUNKJUNKJUNK", "../escape.txt",
                                 "C:/Windows/win.ini"])
def test_unknown_artifact_ref_denied(org: Org, ref: str) -> None:
    res = org.memo("planner", "builder", artifact_refs=[ref])
    assert not res.ok and "unknown artifact ref" in res.output
    assert not org.store.list_memos(org.run.id)


def test_artifact_of_another_run_is_unknown(org: Org) -> None:
    run2 = org.store.create_run(Run(goal="other", company_budget_usd=1.0))
    art = org.store.record_artifact(Artifact(run_id=run2.id, path="x.md", sha256="x",
                                             author_id="someone"))
    res = org.memo("planner", "builder", artifact_refs=[art.id])
    assert not res.ok and "unknown artifact ref" in res.output


# ---- read_file by artifact id -----------------------------------------------------------


def test_read_file_by_artifact_id(org: Org) -> None:
    res = org.call("planner", "write_file", {"path": "src/app.py", "content": "print(1)\n"})
    [art] = org.store.list_artifacts(org.run.id)
    assert art.id in res.output
    assert org.call("builder", "read_file", {"path": art.id}).output == "print(1)\n"
    assert org.call("builder", "read_file", {"path": art.id.lower()}).output == "print(1)\n"
    assert org.call("tester", "read_file", {"path": art.id}).ok  # read-only role too
    # an artifact id reads the CURRENT content of its path
    org.call("planner", "write_file", {"path": "src/app.py", "content": "print(2)\n"})
    assert org.call("builder", "read_file", {"path": art.id}).output == "print(2)\n"


def test_read_file_unknown_artifact_id_denied(org: Org) -> None:
    res = org.call("builder", "read_file", {"path": "01ARZ3NDEKTSV4RRFFQ69G5FAW"})
    assert not res.ok and res.output.startswith("denied:") and "unknown artifact id" in res.output
    assert "unknown artifact id" in org.denied()[-1]


def test_read_file_artifact_id_of_another_run_denied(settings: Settings) -> None:
    org = Org(settings)
    run2 = org.store.create_run(Run(goal="other", company_budget_usd=1.0))
    ws2 = org.services.workspaces.create(run2.id)
    ws2.write_text("secret.txt", "other run")
    art = org.store.record_artifact(Artifact(run_id=run2.id, path="secret.txt", sha256="x",
                                             author_id="someone"))
    res = org.call("builder", "read_file", {"path": art.id})
    assert not res.ok and "unknown artifact id" in res.output


def test_read_file_path_named_like_an_id_still_works(org: Org) -> None:
    name = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    org.ws.write_text(name, "plain file")
    assert org.call("builder", "read_file", {"path": name}).output == "plain file"
