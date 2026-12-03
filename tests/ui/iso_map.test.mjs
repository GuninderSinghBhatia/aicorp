// node --test tests/ui : living office map (src/aicorp/ui/iso/map.js).

import { test } from "node:test";
import assert from "node:assert/strict";

import { buildMap, layoutKey } from "../../src/aicorp/ui/iso/map.js";

function agent(id, team, extra = {}) {
  return { id, name: id, role: "builder", team, protected: false, status: "active", activity: "idle", spent_usd: 0, ...extra };
}

function company(n, teams) {
  const agents = {
    ceo: agent("ceo", "leadership", { role: "ceo" }),
    tester: agent("tester", "independent", { role: "tester", protected: true }),
    hr: agent("hr", "hr", { role: "hr", protected: true }),
  };
  for (let i = 0; i < n; i++) agents[`a${i}`] = agent(`a${i}`, teams[i % teams.length]);
  return agents;
}

const key = (c) => `${c.x},${c.y}`;

function reachable(map) {
  const seen = new Set([key(map.entrance)]);
  const todo = [map.entrance];
  while (todo.length) {
    const c = todo.pop();
    for (const [dx, dy] of [[1, 0], [-1, 0], [0, 1], [0, -1]]) {
      const n = { x: c.x + dx, y: c.y + dy };
      if (n.x < 0 || n.y < 0 || n.x >= map.cols || n.y >= map.rows) continue;
      if (map.blocked[n.y][n.x] || seen.has(key(n))) continue;
      seen.add(key(n));
      todo.push(n);
    }
  }
  return seen;
}

test("every agent gets a desk, retired ones too", () => {
  const agents = company(4, ["engineering"]);
  agents.a1.status = "retired";
  const map = buildMap(agents);
  for (const id of Object.keys(agents)) assert.ok(map.desks[id], `desk for ${id}`);
});

test("protected agents sit in the independent area, the CEO in the ceo area", () => {
  const map = buildMap(company(3, ["engineering"]));
  const area = (id) => map.areas.find((a) => {
    const d = map.desks[id];
    return d.x >= a.x && d.x < a.x + a.w && d.y >= a.y && d.y < a.y + a.h;
  });
  assert.equal(area("tester").id, "independent");
  assert.equal(area("hr").id, "independent");
  assert.equal(area("ceo").id, "ceo");
  assert.equal(area("a0").id, "team:engineering");
});

test("25 agents across 6 teams: desks in bounds, walkable, distinct, reachable", () => {
  const map = buildMap(company(22, ["eng", "qa", "docs", "ops", "data", "design"]));
  assert.equal(Object.keys(map.desks).length, 25);
  const seen = new Set();
  const reach = reachable(map);
  for (const [id, d] of Object.entries(map.desks)) {
    assert.ok(d.x >= 0 && d.y >= 0 && d.x < map.cols && d.y < map.rows, `${id} in bounds`);
    assert.equal(map.blocked[d.y][d.x], false, `${id} seat walkable`);
    assert.ok(!seen.has(key(d)), `${id} seat distinct`);
    seen.add(key(d));
    assert.ok(reach.has(key(d)), `${id} reachable`);
  }
  for (const s of [...map.meetingSeats, ...map.breakSpots, map.ownerSeat, map.exit]) {
    assert.equal(map.blocked[s.y][s.x], false);
    assert.ok(reach.has(key(s)), `reachable ${key(s)}`);
  }
  assert.ok(map.cols <= 40 && map.rows <= 40, `${map.cols}x${map.rows}`);
});

test("every seat faces one of the four directions", () => {
  const map = buildMap(company(5, ["eng"]));
  for (const s of [...Object.values(map.desks), ...map.meetingSeats, ...map.breakSpots, map.ownerSeat]) {
    assert.ok(["n", "s", "e", "w"].includes(s.facing));
  }
});

test("meeting room has 8 seats and the break room at least 6 spots", () => {
  const map = buildMap(company(2, ["eng"]));
  assert.equal(map.meetingSeats.length, 8);
  assert.ok(map.breakSpots.length >= 6);
  assert.equal(new Set(map.meetingSeats.map(key)).size, 8);
});

test("hotspots for the memo board, meeting room, owner seat and kanban", () => {
  const kinds = buildMap(company(2, ["eng"])).hotspots.map((h) => h.kind).sort();
  assert.deepEqual(kinds, ["kanban", "meeting", "memo_board", "owner"]);
});

test("buildMap is deterministic", () => {
  assert.deepEqual(buildMap(company(7, ["a", "b"])), buildMap(company(7, ["a", "b"])));
});

test("layoutKey ignores spend and activity, not membership", () => {
  const a = company(3, ["eng"]);
  const b = structuredClone(a);
  b.a0.spent_usd = 9;
  b.a0.activity = "working";
  b.a0.status = "idle";
  assert.equal(layoutKey(a), layoutKey(b));
  b.a9 = agent("a9", "eng");
  assert.notEqual(layoutKey(a), layoutKey(b));
});

test("the floor plan stays roughly square, the back corner first", () => {
  const map = buildMap(company(22, ["eng", "qa", "docs", "ops", "data", "design"]));
  assert.ok(map.cols <= 28, `${map.cols} cols`);
  assert.ok(map.cols <= map.rows * 1.6, `${map.cols}x${map.rows}`);
  const sides = new Set(map.walls.map((w) => w.side));
  assert.deepEqual([...sides].sort(), ["back", "left"], "only the two back walls stand");
  assert.ok(map.walls.some((w) => w.side === "left" && w.kind === "door" && w.y === map.entrance.y));
});

test("the break room has its vending machine and the lobby its decor", () => {
  const kinds = new Set(buildMap(company(2, ["eng"])).furniture.map((f) => f.kind));
  for (const k of ["vending", "cooler", "coffee", "coffee_table", "sofa", "aquarium", "shelf", "plant", "rack"]) {
    assert.ok(kinds.has(k), k);
  }
});

test("an empty company still has a map", () => {
  const map = buildMap({});
  assert.ok(map.cols > 0 && map.rows > 0);
  assert.deepEqual(map.desks, {});
});
