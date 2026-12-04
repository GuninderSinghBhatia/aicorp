// rooms.js: one room streams at a time, only while open; voice is opt-in.
import test from "node:test";
import assert from "node:assert/strict";

import {
  TEAM_ROOM, createRoomListener, defaultRoom, roomStreamUrl, shouldSpeak, speakerLabel, transcriptUrl,
} from "../../src/aicorp/ui/rooms.js";
import { PREF_DEFAULTS, cleanPrefs } from "../../src/aicorp/ui/prefs.js";
import { bubblesOf } from "../../src/aicorp/ui/iso/behaviour.js";

class FakeSource {
  static last = null;
  constructor(url) {
    this.url = url;
    this.handlers = {};
    this.closed = false;
    FakeSource.last = this;
  }
  addEventListener(name, fn) {
    this.handlers[name] = fn;
  }
  emit(name, data) {
    this.handlers[name]({ data: JSON.stringify(data) });
  }
  close() {
    this.closed = true;
  }
}

const tick = () => new Promise((r) => setTimeout(r, 0));

test("urls", () => {
  assert.equal(transcriptUrl("r 1", "m/1"), "/api/runs/r%201/rooms/m%2F1/transcript");
  assert.equal(roomStreamUrl("r", "team", 7), "/api/runs/r/rooms/team/stream?after_seq=7");
});

test("default room: the waiting seat, then a live meeting, then the newest, then team chat", () => {
  const rooms = [
    { id: "m2", kind: "meeting", live: false },
    { id: "m1", kind: "meeting", live: true },
    { id: TEAM_ROOM, kind: "team", live: true },
  ];
  assert.equal(defaultRoom(rooms, { kind: "meeting", payload: { meeting_id: "m2" } }), "m2");
  assert.equal(defaultRoom(rooms, null), "m1");
  assert.equal(defaultRoom([rooms[0], rooms[2]], null), "m2");
  assert.equal(defaultRoom([rooms[2]], null), TEAM_ROOM);
  assert.equal(defaultRoom([], null), TEAM_ROOM);
});

test("voice is opt-in and only for live lines", () => {
  const line = { speaker: "ceo", text: "hi" };
  assert.equal(PREF_DEFAULTS.voice, false);
  assert.equal(cleanPrefs({ voice: "yes" }).voice, false);
  assert.equal(shouldSpeak(line, { voicePref: false, playback: "opt_in", live: true }), false);
  assert.equal(shouldSpeak(line, { voicePref: true, playback: "off", live: true }), false);
  assert.equal(shouldSpeak(line, { voicePref: true, playback: "opt_in", live: false }), false);
  assert.equal(shouldSpeak({ speaker: "owner", text: "me" }, { voicePref: true, playback: "opt_in", live: true }), false);
  assert.equal(shouldSpeak(line, { voicePref: true, playback: "opt_in", live: true }), true);
});

test("speaker labels show the persona name", () => {
  assert.equal(speakerLabel({ speaker: "planner", persona_name: "Maya" }), "Maya (planner)");
  assert.equal(speakerLabel({ speaker: "planner", persona_name: "planner" }), "planner");
  assert.equal(speakerLabel({ speaker: "owner" }), "You");
});

test("listener: transcript first, then live lines; stop hangs up", async () => {
  const fetched = [];
  const states = [];
  const spoken = [];
  const l = createRoomListener(
    { onChange: (s) => states.push(s), onLine: (line) => spoken.push(line.text) },
    {
      fetchJson: async (url) => {
        fetched.push(url);
        return [{ seq: 4, speaker: "ceo", text: "old" }];
      },
      EventSource: FakeSource,
    },
  );
  await l.listen("r", "m1", { live: true });
  assert.deepEqual(fetched, ["/api/runs/r/rooms/m1/transcript"]);
  const es = FakeSource.last;
  assert.equal(es.url, "/api/runs/r/rooms/m1/stream?after_seq=4");
  es.emit("line", { seq: 4, speaker: "ceo", text: "old" }); // duplicate: ignored
  es.emit("line", { seq: 9, speaker: "planner", text: "new" });
  assert.deepEqual(l.state.lines.map((x) => x.text), ["old", "new"]);
  assert.deepEqual(spoken, ["new"]); // the backlog is never read aloud
  await l.listen("r", "m1"); // same room: nothing new
  assert.equal(fetched.length, 1);
  l.stop();
  assert.equal(es.closed, true);
  assert.equal(l.state.roomId, null);
});

test("listener: a replayed or closed room does not open a stream", async () => {
  FakeSource.last = null;
  const l = createRoomListener({}, { fetchJson: async () => [], EventSource: FakeSource });
  await l.listen("r", "m1", { live: false });
  assert.equal(FakeSource.last, null);
  await l.listen("r", TEAM_ROOM, { live: true });
  const es = FakeSource.last;
  es.emit("end", { status: "finished" });
  assert.equal(es.closed, true);
  assert.equal(l.state.closed, true);
});

test("listener: switching rooms drops a late transcript of the old room", async () => {
  let release;
  const slow = new Promise((r) => { release = r; });
  const l = createRoomListener({}, {
    fetchJson: async (url) => (url.includes("/m1/") ? slow : [{ seq: 1, text: "team" }]),
    EventSource: FakeSource,
  });
  const first = l.listen("r", "m1", { live: false });
  await l.listen("r", TEAM_ROOM, { live: false });
  release([{ seq: 2, text: "late" }]);
  await first;
  await tick();
  assert.equal(l.state.roomId, TEAM_ROOM);
  assert.deepEqual(l.state.lines.map((x) => x.text), ["team"]);
});

test("bubbles show '…' while nobody listens", () => {
  const v = {
    agents: { a1: { id: "a1", name: "ceo" } },
    memos: [],
    last_seq: 3,
    meetings: [{ open: true, transcript: [{ round: 1, speaker: "ceo", text: "" }] }],
  };
  assert.deepEqual(bubblesOf(v), { a1: "…" });
});
