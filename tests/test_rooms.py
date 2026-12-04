"""Listening in (docs/agent-voice-and-meetings.md): the office stream carries no chatter
by default, a room streams only when opened, transcripts replay, and personas are
editable through the API. Uses the fake todo demo company, which holds meetings."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from aicorp.api.app import create_app
from aicorp.api.runner import ThreadRunController
from aicorp.config import Settings
from aicorp.demo import DEMO_GOAL
from aicorp.meetings import rooms
from aicorp.models.events import Event, EventType

WAIT_S = 60.0


def _ev(type_: EventType, payload: dict[str, Any], seq: int, actor: str = "a1",
        id_: str | None = None) -> Event:
    e = Event(company_id="r", run_id="r", type=type_, actor_id=actor, payload=payload, seq=seq)
    return e.model_copy(update={"id": id_}) if id_ else e


# ---- unit --------------------------------------------------------------------------------

def test_quiet_drops_only_the_words() -> None:
    msg = _ev(EventType.MEETING_MESSAGE, {"meeting_id": "m1", "round": 1, "speaker": "ceo",
                                          "text": "secret plan"}, 3)
    q = rooms.quiet(msg)
    assert "text" not in q.payload and q.payload["speaker"] == "ceo"
    assert q.payload["meeting_id"] == "m1" and q.seq == 3
    assert msg.payload["text"] == "secret plan"  # the log itself is untouched
    memo = _ev(EventType.MEMO_SENT, {"subject": "s", "body": "b"}, 4)
    assert rooms.quiet(memo) is memo


def test_rooms_list_and_lines() -> None:
    events = [
        _ev(EventType.MEETING_STARTED, {"agenda": "Kickoff", "trigger": "after_planning"}, 1,
            id_="m1"),
        _ev(EventType.MEETING_MESSAGE, {"meeting_id": "m1", "round": 1, "speaker": "ceo",
                                        "text": "hello"}, 2),
        _ev(EventType.AGENT_SAID, {"room": "team", "speaker": "builder", "text": "on it",
                                   "to": ["planner"]}, 3),
    ]
    listed = rooms.list_rooms(events, "running")
    assert [r["id"] for r in listed] == ["m1", "team"]
    assert listed[0]["live"] and listed[0]["lines"] == 1 and listed[1]["lines"] == 1
    assert "text" not in json.dumps(listed)  # counts only
    decided = [*events, _ev(EventType.MEETING_DECISION, {"meeting_id": "m1"}, 4)]
    assert not rooms.list_rooms(decided, "running")[0]["live"]
    who = {"builder": {"persona_name": "Maya", "pitch": 1.1, "rate": 1.0}}
    team = rooms.room_lines(events, "team", who)
    assert team == [{"seq": 3, "ts": events[2].ts.isoformat(), "room": "team",
                     "speaker": "builder", "persona_name": "Maya", "text": "on it",
                     "to": ["planner"], "voice": {"pitch": 1.1, "rate": 1.0}}]
    assert [line["text"] for line in rooms.room_lines(events, "m1")] == ["hello"]


# ---- through the API, with a real (fake-model) company ------------------------------------

@pytest.fixture
def api(settings: Settings, monkeypatch: pytest.MonkeyPatch
        ) -> Iterator[tuple[TestClient, ThreadRunController, Settings]]:
    monkeypatch.setenv("AICORP_SANDBOX", "subprocess")
    settings.meeting_triggers = ["after_planning"]  # conftest turns meetings off
    ctl = ThreadRunController(settings, fake=True, demo="todo")
    app = create_app(settings, fake=True, demo="todo", controller=ctl, poll_interval_s=0.02)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client, ctl, settings


def _run_to_first_meeting(client: TestClient, ctl: ThreadRunController) -> str:
    r = client.post("/api/runs", json={"goal": DEMO_GOAL})
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    assert ctl.wait_idle(run_id, WAIT_S)
    r = client.post(f"/api/runs/{run_id}/approve", json={"approved": True})
    assert r.status_code == 202, r.text
    assert ctl.wait_idle(run_id, WAIT_S)
    return run_id


def _sse(client: TestClient, url: str) -> list[dict[str, Any]]:
    with client.stream("GET", url) as r:
        assert r.status_code == 200
        text = "".join(r.iter_text())
    out = []
    for block in text.split("\n\n"):
        if block.strip():
            msg = dict(line.partition(": ")[::2] for line in block.split("\n"))
            out.append({"event": msg["event"], "data": json.loads(msg["data"])})
    return out


def test_office_hears_nothing_until_a_room_is_opened(
        api: tuple[TestClient, ThreadRunController, Settings]) -> None:
    client, ctl, _ = api
    assert client.get("/api/meetings/settings").json() == {
        "listen_default": False, "stream_on_room_click": True, "voice_playback": "opt_in",
        "transcript_store": True,
        "notify_human_only_on": ["decision_needed", "budget_block", "task_done"]}
    run_id = _run_to_first_meeting(client, ctl)

    events = client.get(f"/api/runs/{run_id}/events").json()
    said = [e for e in events if e["type"] == "meeting.message"]
    assert said, "the demo company holds a kickoff meeting"
    assert all("text" not in e["payload"] for e in said)
    snap = client.get(f"/api/runs/{run_id}/snapshot").json()
    assert all(line["text"] == "" for m in snap["meetings"] for line in m["transcript"])

    listed = client.get(f"/api/runs/{run_id}/rooms").json()
    meeting = next(r for r in listed if r["kind"] == "meeting")
    assert meeting["live"] and meeting["lines"] == len(said)
    lines = client.get(f"/api/runs/{run_id}/rooms/{meeting['id']}/transcript").json()
    assert [line["seq"] for line in lines] == [e["seq"] for e in said]
    assert all(line["text"] for line in lines)
    assert all(line["persona_name"] and "voice" in line for line in lines)
    assert client.get(f"/api/runs/{run_id}/rooms/nope/transcript").status_code == 404

    # Finish the run (skip the owner's seats); the open room's stream then replays and ends.
    r = client.post(f"/api/runs/{run_id}/say", json={"skip": True, "skip_meetings": True})
    assert r.status_code == 202, r.text
    assert ctl.wait_idle(run_id, WAIT_S)
    frames = _sse(client, f"/api/runs/{run_id}/rooms/{meeting['id']}/stream")
    got = [f["data"]["text"] for f in frames if f["event"] == "line"]
    assert got and got[:len(lines)] == [line["text"] for line in lines]
    assert frames[-1]["event"] in ("closed", "end")
    office = _sse(client, f"/api/runs/{run_id}/stream")
    for f in office:
        if f["event"] in ("meeting.message", "agent.said"):
            assert "text" not in f["data"]["payload"]


def test_listen_default_streams_chatter_to_the_office(
        api: tuple[TestClient, ThreadRunController, Settings]) -> None:
    client, ctl, settings = api
    settings.meetings_listen_default = True
    run_id = _run_to_first_meeting(client, ctl)
    said = [e for e in client.get(f"/api/runs/{run_id}/events").json()
            if e["type"] == "meeting.message"]
    assert said and all(e["payload"].get("text") for e in said)


def test_every_agent_has_a_distinct_persona_and_the_owner_can_edit_it(
        api: tuple[TestClient, ThreadRunController, Settings]) -> None:
    client, ctl, _ = api
    run_id = _run_to_first_meeting(client, ctl)
    org = client.get(f"/api/runs/{run_id}/org").json()
    assert len(org) >= 4
    names = [a["persona"]["name"] for a in org]
    assert len(set(names)) == len(names)
    planner = next(a for a in org if a["role"] == "planner")
    builder = next(a for a in org if a["role"] == "builder")

    url = f"/api/runs/{run_id}/agents/{planner['id']}/persona"
    assert client.get(url).json()["persona"] == planner["persona"]
    new = {**planner["persona"], "name": "Juniper", "voice": "slow, kind, precise"}
    r = client.put(url, json=new)
    assert r.status_code == 200, r.text
    assert r.json()["persona"]["name"] == "Juniper" and r.json()["warning"] is None
    clone = {**builder["persona"]}
    r = client.put(url, json=clone)
    assert r.status_code == 200 and "sounds a lot like builder" in r.json()["warning"]
    events = client.get(f"/api/runs/{run_id}/events").json()
    upd = [e for e in events if e["type"] == "persona.updated" and e["target_id"] == planner["id"]]
    assert [e["actor_id"] for e in upd] == ["owner", "owner"]
    assert client.put(url, json={"name": " ", "voice": "x"}).status_code == 422
    assert client.get(f"/api/runs/{run_id}/agents/NOPE/persona").status_code == 404
