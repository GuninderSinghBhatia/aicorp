// node --test tests/ui : where agents belong and their errands (iso/behaviour.js).

import { test } from "node:test";
import assert from "node:assert/strict";

import { foldAll, reduce, initialState, view } from "../../src/aicorp/ui/state.js";
import { buildMap } from "../../src/aicorp/ui/iso/map.js";
import { bubblesOf, errandsBetween, placeOf, placesOf } from "../../src/aicorp/ui/iso/behaviour.js";

let seq = 0;
const ev = (type, extra = {}) => ({ seq: ++seq, type, run_id: "r", actor_id: "system", target_id: null, payload: {}, ...extra });
const hire = (id, extra = {}) => ev("agent.hired", { target_id: id, payload: { name: id, role: "builder", team: "eng", ...extra } });

function base() {
  seq = 0;
  return [
    ev("run.started", { payload: { goal: "g", budget_usd: 1 } }),
    ev("org.approved"),
    hire("ceo", { role: "ceo", team: "leadership", name: "ceo" }),
    hire("bob"),
    hire("amy"),
    hire("tester", { role: "tester", team: "independent", protected: true }),
  ];
}

const at = (events) => {
  const v = view(foldAll(events));
  return { v, map: buildMap(v.agents) };
};

test("a fresh hire who has not worked yet sits at the desk", () => {
  const { v, map } = at(base());
  const p = placeOf(v.agents.bob, v, map);
  assert.equal(p.where, "desk");
  assert.deepEqual(p.seat, map.desks.bob);
  assert.equal(p.icon, null);
});

test("working → desk, typing, working icon", () => {
  const evs = base();
  evs.push(ev("llm.call", { actor_id: "bob" }));
  const { v, map } = at(evs);
  assert.deepEqual(placeOf(v.agents.bob, v, map), { where: "desk", seat: map.desks.bob, pose: "type", icon: "working" });
});

test("blocked → desk, sitting, blocked icon", () => {
  const evs = base();
  evs.push(ev("llm.call", { actor_id: "bob" }), ev("tool.denied", { actor_id: "bob" }));
  const { v, map } = at(evs);
  const p = placeOf(v.agents.bob, v, map);
  assert.equal(p.where, "desk");
  assert.equal(p.pose, "sit");
  assert.equal(p.icon, "blocked");
});

test("idle after work → a break spot, the same one every time", () => {
  const evs = base();
  evs.push(ev("llm.call", { actor_id: "bob" }), ev("agent.idle", { target_id: "bob" }));
  const { v, map } = at(evs);
  const p = placeOf(v.agents.bob, v, map);
  assert.equal(p.where, "break");
  assert.equal(p.icon, "idle");
  assert.ok(map.breakSpots.some((s) => s.x === p.seat.x && s.y === p.seat.y));
  assert.deepEqual(placeOf(v.agents.bob, v, map), p);
});

test("idle agents never share a break spot", () => {
  const evs = base();
  for (const id of ["bob", "amy", "ceo"]) evs.push(ev("llm.call", { actor_id: id }), ev("agent.idle", { target_id: id }));
  const { v, map } = at(evs);
  const spots = Object.values(placesOf(v, map)).filter((p) => p.where === "break").map((p) => `${p.seat.x},${p.seat.y}`);
  assert.equal(spots.length, 3);
  assert.equal(new Set(spots).size, 3);
});

test("retired → gone", () => {
  const evs = base();
  evs.push(ev("agent.retired", { target_id: "amy" }));
  const { v, map } = at(evs);
  assert.equal(placeOf(v.agents.amy, v, map).where, "gone");
});

test("an open meeting seats its participants, a closed one sends them back", () => {
  const evs = base();
  evs.push(ev("meeting.started", { id: "m1", payload: { participant_names: ["bob", "ceo"], trigger: "after_planning" } }));
  let { v, map } = at(evs);
  const p = placeOf(v.agents.bob, v, map);
  assert.equal(p.where, "meeting");
  assert.equal(p.icon, "meeting");
  assert.ok(map.meetingSeats.some((s) => s.x === p.seat.x && s.y === p.seat.y));
  assert.equal(placeOf(v.agents.amy, v, map).where, "desk");
  evs.push(ev("meeting.decision", { payload: { meeting_id: "m1", decision: "go" } }));
  ({ v, map } = at(evs));
  assert.equal(placeOf(v.agents.bob, v, map).where, "desk");
});

test("a participant name that matches no agent seats nobody", () => {
  const evs = base();
  evs.push(ev("meeting.started", { id: "m1", payload: { participant_names: ["ghost"] } }));
  const { v, map } = at(evs);
  assert.ok(Object.values(placesOf(v, map)).every((p) => p.where !== "meeting"));
});

test("two agents with the same name are both seated, on different seats", () => {
  const evs = base();
  evs.push(hire("bob2", { name: "bob" }));
  evs.push(ev("meeting.started", { id: "m1", payload: { participant_names: ["bob"] } }));
  const { v, map } = at(evs);
  const a = placeOf(v.agents.bob, v, map);
  const b = placeOf(v.agents.bob2, v, map);
  assert.equal(a.where, "meeting");
  assert.equal(b.where, "meeting");
  assert.notDeepEqual(a.seat, b.seat);
});

test("kill switch: same place, standing, alarm icon", () => {
  const evs = base();
  evs.push(ev("llm.call", { actor_id: "bob" }));
  const before = at(evs);
  evs.push(ev("killswitch.engaged"));
  const { v, map } = at(evs);
  const p = placeOf(v.agents.bob, v, map);
  assert.equal(p.where, placeOf(before.v.agents.bob, before.v, before.map).where);
  assert.equal(p.pose, "stand");
  assert.equal(p.icon, "alarm");
});

test("run finished: everyone at the desk, idle icon; the tester shows the verdict", () => {
  const evs = base();
  evs.push(ev("llm.call", { actor_id: "bob" }), ev("agent.idle", { target_id: "bob" }));
  evs.push(ev("test.verdict", { payload: { passed: true } }), ev("run.finished"));
  const { v, map } = at(evs);
  const bob = placeOf(v.agents.bob, v, map);
  assert.equal(bob.where, "desk");
  assert.equal(bob.icon, "idle");
  assert.equal(placeOf(v.agents.tester, v, map).icon, "pass");
});

test("places are the same whether the view was folded at once or step by step", () => {
  const evs = base();
  evs.push(ev("llm.call", { actor_id: "bob" }), ev("meeting.started", { id: "m1", payload: { participant_names: ["amy"] } }));
  let s = initialState();
  for (const e of evs) s = reduce(s, e);
  const a = view(s);
  const b = view(foldAll(evs));
  const map = buildMap(a.agents);
  assert.deepEqual(placesOf(a, map), placesOf(b, map));
});

test("errands: none on reload, one per new memo, none when scrubbing back", () => {
  const evs = base();
  const prev = view(foldAll(evs));
  assert.deepEqual(errandsBetween(null, prev), []);
  evs.push(ev("memo.sent", { actor_id: "bob", target_id: "amy", payload: { memo_id: "x", subject: "hi" } }));
  const next = view(foldAll(evs));
  assert.deepEqual(errandsBetween(prev, next), [{ agentId: "bob", kind: "memo", toAgentId: "amy" }]);
  assert.deepEqual(errandsBetween(next, prev), []);
});

test("errands: memos to the owner or from the system send nobody walking", () => {
  const evs = base();
  const prev = view(foldAll(evs));
  evs.push(ev("memo.sent", { actor_id: "bob", target_id: "owner", payload: { memo_id: "x" } }));
  evs.push(ev("memo.sent", { actor_id: "system", target_id: "amy", payload: { memo_id: "y" } }));
  assert.deepEqual(errandsBetween(prev, view(foldAll(evs))), []);
});

test("errands: the tester starting work goes to collect it", () => {
  const evs = base();
  evs.push(ev("llm.call", { actor_id: "bob" }));
  const prev = view(foldAll(evs));
  evs.push(ev("llm.call", { actor_id: "tester" }));
  const errs = errandsBetween(prev, view(foldAll(evs)));
  assert.deepEqual(errs, [{ agentId: "tester", kind: "collect", toAgentId: "bob" }]);
});

test("bubbles: meeting lines while a meeting is open, else recent memo subjects", () => {
  const evs = base();
  evs.push(ev("memo.sent", { actor_id: "bob", target_id: "amy", payload: { memo_id: "x", subject: "spec ready" } }));
  assert.equal(bubblesOf(view(foldAll(evs))).bob, "spec ready");
  evs.push(ev("meeting.started", { id: "m1", payload: { participant_names: ["amy"] } }));
  evs.push(ev("meeting.message", { payload: { meeting_id: "m1", round: 1, speaker: "amy", text: "ship it" } }));
  const b = bubblesOf(view(foldAll(evs)));
  assert.equal(b.amy, "ship it");
});
