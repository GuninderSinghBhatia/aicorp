"""Postgres checkpointer (V5 S1) and a full fake-LLM company run on Postgres, including
resuming an interrupted run in a fresh Company (as a restarted process would).

Needs AICORP_TEST_DATABASE_URL; skipped when unset. Each test uses a fresh schema.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any, TypedDict

import pytest

from aicorp.bus.hashchain import verify
from aicorp.config import Settings
from aicorp.models.events import EventType
from tests.test_bus_pg import fresh_schema_url

DB_URL = os.environ.get("AICORP_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not DB_URL, reason="AICORP_TEST_DATABASE_URL is not set")


@pytest.fixture
def pg_url() -> Iterator[str]:
    with fresh_schema_url() as url:
        yield url


# ---- the checkpointer on its own ------------------------------------------------------


class _S(TypedDict):
    n: int
    answer: str


def _graph(checkpointer: Any) -> Any:
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import interrupt

    def bump(state: _S) -> dict[str, Any]:
        return {"n": state["n"] + 1}

    def ask(state: _S) -> dict[str, Any]:
        return {"answer": interrupt({"question": "go?"})}

    g = StateGraph(_S)
    g.add_node("bump", bump)
    g.add_node("ask", ask)
    g.add_edge(START, "bump")
    g.add_edge("bump", "ask")
    g.add_edge("ask", END)
    return g.compile(checkpointer=checkpointer)


def test_checkpointer_survives_a_fresh_saver(pg_url: str, tmp_path: Path) -> None:
    from langgraph.types import Command

    from aicorp.runtime.checkpoint import open_checkpointer

    settings = Settings(home=tmp_path / "home", database_url=pg_url)
    saver, close = open_checkpointer(settings)
    cfg = {"configurable": {"thread_id": "t1"}}
    try:
        assert type(saver).__name__ == "PostgresSaver"
        out = _graph(saver).invoke({"n": 1, "answer": ""}, cfg)
        assert "__interrupt__" in out
    finally:
        close()
    assert not settings.checkpoint_path.exists()  # nothing written to SQLite

    saver2, close2 = open_checkpointer(settings)  # "a new process": setup() is idempotent
    try:
        graph = _graph(saver2)
        assert graph.get_state(cfg).next == ("ask",)
        final = graph.invoke(Command(resume="yes"), cfg)
        assert final == {"n": 2, "answer": "yes"}
    finally:
        close2()


def test_checkpoint_setup_creates_its_tables_once(pg_url: str) -> None:
    import psycopg

    from aicorp.runtime.checkpoint import open_postgres_checkpointer

    for _ in range(2):
        _, close = open_postgres_checkpointer(pg_url)
        close()
    with psycopg.connect(pg_url, autocommit=True) as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema()")}
        versions = [r[0] for r in conn.execute("SELECT v FROM checkpoint_migrations")]
    assert {"checkpoints", "checkpoint_blobs", "checkpoint_writes"} <= tables
    assert len(versions) == len(set(versions))


# ---- a full company run on Postgres -----------------------------------------------------


@pytest.fixture
def pg_settings(settings: Settings, pg_url: str) -> Settings:
    settings.database_url = pg_url
    return settings


def test_fake_run_end_to_end_with_resume_in_a_fresh_company(pg_settings: Settings) -> None:
    from aicorp.bus.store_pg import PostgresStore
    from aicorp.demo import DEMO_GOAL, build_demo_llm
    from aicorp.runtime.company import Company
    from aicorp.services import build_services

    # Process 1: start the run; it stops at the owner's approval gate (an interrupt).
    services = build_services(pg_settings, llm=build_demo_llm())
    assert isinstance(services.store, PostgresStore)
    company = Company(services)
    started = company.start(DEMO_GOAL)
    assert started.awaiting_approval and started.status == "awaiting_approval"
    run_id = started.run_id
    company.close()
    services.store.close()  # type: ignore[attr-defined]

    # Process 2: brand-new services and Company resume it from the Postgres checkpoint.
    services2 = build_services(pg_settings, llm=build_demo_llm(skip_planning=True))
    company2 = Company(services2)
    try:
        assert company2.report(run_id).awaiting_approval
        report = company2.approve(run_id)
        assert report.status == "finished", report.failure_reason
        assert report.verdict is not None and report.verdict.passed
        assert report.verdict.exit_code == 0

        store = services2.store
        events = store.events.query(run_id)
        types = [e.type for e in events]
        order = [EventType.RUN_STARTED, EventType.ORG_PROPOSED, EventType.HUMAN_INTERRUPT,
                 EventType.HUMAN_REPLY, EventType.ORG_APPROVED, EventType.RUN_DONE_DECLARED,
                 EventType.TEST_STARTED, EventType.TEST_VERDICT, EventType.RUN_FINISHED]
        positions = [types.index(t) for t in order]
        assert positions == sorted(positions)
        assert types.count(EventType.ORG_PROPOSED) == 1  # planning was not redone
        hired = sorted(e.payload["name"] for e in events if e.type == EventType.AGENT_HIRED)
        assert hired == ["builder", "ceo", "fixer", "hr", "planner", "tester"]
        assert types.count(EventType.LLM_CALL) == types.count(EventType.BUDGET_CHARGED)
        assert report.spent_usd == pytest.approx(store.run_spent(run_id))
        assert sum(e.cost_usd for e in events if e.type == EventType.BUDGET_CHARGED) \
            == pytest.approx(report.spent_usd)
        # The whole run, written by two "processes", is one intact hash chain.
        assert verify(events, store.events.hashes(run_id)) == (True, None, "ok")
        assert store.get_run(run_id).status == "finished"
    finally:
        company2.close()
        services2.store.close()  # type: ignore[attr-defined]
    # Nothing went to the SQLite files.
    assert not pg_settings.db_path.exists()
    assert not pg_settings.checkpoint_path.exists()
