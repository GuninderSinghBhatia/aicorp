"""Agent personas and `say` lines (docs/agent-voice-and-meetings.md): HR fills in and keeps
personas distinct, sub-agents get a toned-down copy, personas persist and stay style only,
and a memo's `say` line goes to the team chat room without touching the memo."""

from __future__ import annotations

from pathlib import Path

import pytest

from aicorp.bus.store import SqliteStore
from aicorp.config import Settings
from aicorp.models.events import EventType
from aicorp.models.org import AgentSpec, HireRequest
from aicorp.models.persona import Persona
from aicorp.models.run import Run
from aicorp.roles import personas
from aicorp.roles.prompts import build_turn_messages
from tests.fakes import InMemoryStore
from tests.test_collab_memos import Org


def _spec(run_id: str, name: str, role: str = "builder", **kw: object) -> AgentSpec:
    fields: dict[str, object] = dict(
        run_id=run_id, name=name, role=role, team="engineering", parent_id=None,
        reports_to="owner", system_prompt=f"You are {name}.", tools=["send_memo"],
        model="fake:scripted", budget_usd=0.1, depth=1)
    fields.update(kw)
    return AgentSpec(**fields)  # type: ignore[arg-type]


MAYA = Persona(name="Maya", voice="calm, dry humor, thinks out loud",
               quirks=["says 'okay so' before a plan", "hates vague specs"],
               catchphrase_limit=20)


# ---- the model ---------------------------------------------------------------------------

def test_persona_cleans_its_fields() -> None:
    p = Persona(name="  Maya  ", voice="a" * 200, quirks=["x", "x", "y", "z", " "])
    assert p.name == "Maya"
    assert len(p.voice) == 80
    assert p.quirks == ["x", "y"]  # deduplicated, at most two
    with pytest.raises(ValueError):
        Persona(name="   ", voice="v")


# ---- HR: generate, keep distinct, tone down for sub-agents -------------------------------

def test_hr_fills_in_distinct_personas_for_a_whole_company() -> None:
    store = InMemoryStore()
    run = store.create_run(Run(goal="g", company_budget_usd=1.0))
    for i in range(12):
        personas.hire(store, _spec(run.id, f"a{i}", role=f"r{i % 3}"), actor_id="system")
    people = [a.persona for a in store.list_agents(run.id)]
    assert all(p is not None for p in people)
    names = [p.name for p in people if p]
    assert len(set(names)) == len(names)
    voices = [(p.tts_pitch, p.tts_rate) for p in people if p]
    assert len(set(voices)) == len(voices)  # everyone has their own read-aloud voice
    for i, a in enumerate(people):
        for b in people[i + 1:]:
            assert a and b and not personas.near_duplicate(a, b)


def test_generation_is_deterministic_for_replays() -> None:
    a = personas.generate("run1", "builder", "builder")
    b = personas.generate("run1", "builder", "builder")
    assert a == b


def test_ceo_persona_is_kept_and_a_near_duplicate_is_replaced() -> None:
    store = InMemoryStore()
    run = store.create_run(Run(goal="g", company_budget_usd=1.0))
    first = personas.hire(store, _spec(run.id, "planner", persona=MAYA), actor_id="ceo")
    assert first.persona == MAYA.model_copy(update={"tts_pitch": first.persona.tts_pitch,
                                                     "tts_rate": first.persona.tts_rate})
    twin = MAYA.model_copy(update={"name": "maya"})  # same name, different case
    second = personas.hire(store, _spec(run.id, "builder", persona=twin), actor_id="ceo")
    assert second.persona is not None and second.persona.name.casefold() != "maya"
    updates = [e for e in store.events.query(run.id) if e.type == EventType.PERSONA_UPDATED]
    assert len(updates) == 1 and updates[0].target_id == second.id
    assert "too close to planner" in updates[0].payload["reason"]


def test_near_duplicate_catches_same_voice_and_habits_under_another_name() -> None:
    other = MAYA.model_copy(update={"name": "Theo", "voice": "calm, dry humour, thinks aloud"})
    assert personas.near_duplicate(MAYA, other)
    assert not personas.near_duplicate(MAYA, personas.generate("r", "x", "builder", [MAYA]))


def test_sub_agent_gets_a_toned_down_version_of_its_parent(settings: Settings) -> None:
    org = Org(settings)
    parent = org.store.set_agent_persona(org.agent("builder").id, MAYA, actor_id="owner",
                                         reason="test")
    child = personas.hire(org.store, _spec(org.run.id, "intern1", role="intern",
                                            parent_id=parent.id), actor_id=parent.id,
                          parent=parent)
    p = child.persona
    assert p is not None
    assert p.inherited_from == "builder"
    assert p.name != "Maya"
    assert "calm, dry humor" in p.voice and p.voice != MAYA.voice
    assert len(p.quirks) == 1 and p.quirks[0] not in MAYA.quirks
    assert p.tone_with_peers == MAYA.tone_with_peers


def test_hire_uses_the_callers_persona_or_tones_down_the_parent(settings: Settings) -> None:
    from tests.test_hiring import Co, req  # noqa: PLC0415

    co = Co(settings)
    builder = co.store.set_agent_persona(co.builder.id, MAYA, actor_id="owner", reason="t")
    kid = co.hiring.hire(builder, req("intern1"))
    assert kid.persona is not None and kid.persona.inherited_from == "builder"
    own = Persona(name="Zelda", voice="booming, theatrical, loves a metaphor")  # not in the pool
    kid2 = co.hiring.hire(co.get("builder"), req("intern2", persona=own))
    assert kid2.persona is not None and kid2.persona.name == "Zelda"
    assert isinstance(HireRequest.model_json_schema()["properties"]["persona"], dict)


# ---- persistence ------------------------------------------------------------------------

def test_persona_survives_a_restart_and_owner_edits_are_events(tmp_path: Path) -> None:
    db = tmp_path / "a.db"
    store = SqliteStore(db)
    run = store.create_run(Run(goal="g", company_budget_usd=1.0))
    agent = personas.hire(store, _spec(run.id, "planner", persona=MAYA), actor_id="ceo")
    hired = [e for e in store.events.query(run.id) if e.type == EventType.AGENT_HIRED][-1]
    assert hired.payload["persona"]["name"] == "Maya"
    store.close()

    again = SqliteStore(db)
    got = again.get_agent(agent.id)
    assert got.persona is not None and got.persona.name == "Maya"
    edited = again.set_agent_persona(agent.id, got.persona.model_copy(update={"name": "May"}),
                                     actor_id="owner", reason="edited by the owner")
    assert again.get_agent(agent.id).persona == edited.persona
    last = again.events.query(run.id)[-1]
    assert last.type == EventType.PERSONA_UPDATED and last.actor_id == "owner"
    assert last.payload["persona"]["name"] == "May"
    again.close()


def test_an_agent_without_persona_keeps_the_old_hire_payload(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "b.db")
    run = store.create_run(Run(goal="g", company_budget_usd=1.0))
    store.add_agent(_spec(run.id, "x"), actor_id="system")
    hired = store.events.query(run.id)[-1]
    assert "persona" not in hired.payload
    assert store.get_agent_by_name(run.id, "x").persona is None  # type: ignore[union-attr]
    store.close()


# ---- style only -------------------------------------------------------------------------

def test_turn_prompt_puts_the_persona_in_the_system_prompt_as_style_only(settings: Settings) -> None:
    org = Org(settings)
    agent = org.store.set_agent_persona(org.agent("builder").id, MAYA, actor_id="owner",
                                        reason="t")
    run = org.store.get_run(org.run.id)
    system, task = build_turn_messages(agent, run, [], [], 0.1, org.store.list_agents(run.id))
    assert "You go by Maya" in str(system.content)
    assert personas.STYLE_ONLY in str(system.content)
    assert "Maya" not in str(task.content)  # the task prompt stays separate
    plain = org.agent("planner")
    system2, _ = build_turn_messages(plain, run, [], [], 0.1, org.store.list_agents(run.id))
    assert "Your persona" not in str(system2.content)


def test_clean_say_caps_length_and_enforces_the_catchphrase_limit() -> None:
    long = "One. Two! Three? Four."
    assert personas.clean_say(long, None) == "One. Two!"
    assert len(personas.clean_say("word " * 100, None)) <= personas.SAY_MAX_CHARS
    assert personas.clean_say("okay so, here's the plan.", MAYA, []) == "okay so, here's the plan."
    recent = ["Okay so we start with auth."]
    assert personas.clean_say("okay so, here's the plan.", MAYA, recent) == "Here's the plan."
    far = ["Okay so we start."] + ["fine."] * 19
    assert personas.catchphrase_allowed(MAYA, far)


# ---- `say` lines on memos ---------------------------------------------------------------

def test_memo_say_line_goes_to_the_team_room_and_never_changes_the_memo(settings: Settings) -> None:
    org = Org(settings)
    org.store.set_agent_persona(org.agent("builder").id, MAYA, actor_id="owner", reason="t")
    r = org.call("builder", "send_memo", {
        "to": "planner", "kind": "question", "subject": "Auth?", "body": "Which auth flow?",
        "say": "hm, that spec is missing the auth flow. Also more. And more."})
    assert r.ok, r
    events = org.store.events.query(org.run.id)
    sent = [e for e in events if e.type == EventType.MEMO_SENT][-1]
    assert "say" not in sent.payload and sent.payload["body"] == "Which auth flow?"
    said = [e for e in events if e.type == EventType.AGENT_SAID]
    assert len(said) == 1
    p = said[0].payload
    assert p["room"] == "team" and p["speaker"] == "builder" and p["persona_name"] == "Maya"
    assert p["to"] == ["planner"] and p["memo_ids"] == [sent.payload["memo_id"]]
    assert p["text"] == "hm, that spec is missing the auth flow. Also more."


def test_memo_without_say_line_says_nothing(settings: Settings) -> None:
    org = Org(settings)
    assert org.call("builder", "send_memo", {
        "to": "planner", "kind": "status", "subject": "done", "body": "done"}).ok
    assert not [e for e in org.store.events.query(org.run.id) if e.type == EventType.AGENT_SAID]
