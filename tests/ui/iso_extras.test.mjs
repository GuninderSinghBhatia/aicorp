// node --test tests/ui : office extras: time of day (iso/ambience.js), display prefs
// (prefs.js), break-room life (iso/behaviour.js), decor in the map and its art.

import { test } from "node:test";
import assert from "node:assert/strict";

import { LIGHT, PHASES, currentPhase, lightFor, phaseAt } from "../../src/aicorp/ui/iso/ambience.js";
import { PREF_DEFAULTS, cleanPrefs, loadPrefs, savePrefs } from "../../src/aicorp/ui/prefs.js";
import { idleLifeIcon } from "../../src/aicorp/ui/iso/behaviour.js";
import { buildMap } from "../../src/aicorp/ui/iso/map.js";
import { ICON_KINDS, catFrames, glowSprite, rugSprite, wallSprite } from "../../src/aicorp/ui/iso/art.js";

test("the clock maps to dawn, day, dusk and night", () => {
  assert.equal(phaseAt(3), "night");
  assert.equal(phaseAt(6.5), "dawn");
  assert.equal(phaseAt(12), "day");
  assert.equal(phaseAt(19), "dusk");
  assert.equal(phaseAt(22), "night");
  assert.equal(phaseAt(-1), "night");
  assert.equal(phaseAt(24 + 12), "day");
});

test("a fixed light ignores the clock; auto follows it", () => {
  const noon = new Date(2026, 0, 1, 12, 0);
  assert.equal(currentPhase("night", noon), "night");
  assert.equal(currentPhase("auto", noon), "day");
  assert.equal(currentPhase("nonsense", new Date(2026, 0, 1, 23, 0)), "night");
});

test("every phase has a light; only daylight has no wash", () => {
  for (const p of PHASES) {
    const l = lightFor(p);
    assert.ok(l.glass && l.lawn && l.lawnDot, p);
  }
  assert.equal(LIGHT.day.wash, null);
  assert.ok(LIGHT.night.wash && LIGHT.night.lamps);
  assert.equal(lightFor("bogus"), LIGHT.day);
});

test("prefs: unknown keys and wrong types fall back to the defaults", () => {
  assert.deepEqual(cleanPrefs(null), PREF_DEFAULTS);
  const p = cleanPrefs({ light: "night", names: false, pet: "yes", evil: 1, sounds: true });
  assert.equal(p.light, "night");
  assert.equal(p.names, false);
  assert.equal(p.pet, true, "a string is not a boolean");
  assert.equal(p.sounds, true);
  assert.ok(!("evil" in p));
  assert.equal(cleanPrefs({ light: "noon" }).light, "auto");
});

test("prefs round-trip through storage, and a broken store is harmless", () => {
  const mem = new Map();
  const store = { getItem: (k) => mem.get(k) ?? null, setItem: (k, v) => mem.set(k, v) };
  savePrefs({ ...PREF_DEFAULTS, light: "dusk", bubbles: false }, store);
  assert.deepEqual(loadPrefs(store), { ...PREF_DEFAULTS, light: "dusk", bubbles: false });
  const broken = { getItem: () => "{not json", setItem: () => { throw new Error("full"); } };
  assert.deepEqual(loadPrefs(broken), PREF_DEFAULTS);
  assert.doesNotThrow(() => savePrefs(PREF_DEFAULTS, broken));
});

test("break-room life: a known icon, steady within a beat, varied across people", () => {
  for (let t = 0; t < 60; t += 0.5) assert.ok(ICON_KINDS.includes(idleLifeIcon("ada", t)));
  const seen = new Set();
  for (let t = 0; t < 120; t += 1) seen.add(idleLifeIcon("ada", t));
  assert.ok(seen.size >= 3, `only ${[...seen]}`);
  const at0 = ["a", "b", "c", "d", "e", "f"].map((id) => idleLifeIcon(id, 0));
  assert.ok(new Set(at0).size > 1, "everyone does the same thing at once");
});

function company(n) {
  const agents = { ceo: { id: "ceo", name: "ceo", role: "ceo", team: "leadership", protected: false, status: "active" } };
  for (let i = 0; i < n; i++) agents[`a${i}`] = { id: `a${i}`, name: `a${i}`, role: "builder", team: i % 2 ? "eng" : "qa", protected: false, status: "active" };
  return agents;
}

test("rugs lie inside the floor and never block a seat", () => {
  const map = buildMap(company(9));
  assert.ok(map.rugs.length >= 3);
  for (const r of map.rugs) {
    assert.ok(r.x >= 0 && r.y >= 0 && r.x + r.w <= map.cols && r.y + r.h <= map.rows, JSON.stringify(r));
  }
  for (const s of [...Object.values(map.desks), ...map.meetingSeats, ...map.breakSpots, map.ownerSeat]) {
    assert.equal(map.blocked[s.y][s.x], false);
  }
});

test("the new decor is placed, with a screen and a TV on the back wall", () => {
  const map = buildMap(company(2));
  const kinds = new Set(map.furniture.map((f) => f.kind));
  for (const k of ["lamp", "fridge", "arcade", "beanbag", "printer", "filing", "bin"]) assert.ok(kinds.has(k), k);
  const wallKinds = new Set(map.walls.map((w) => w.kind));
  assert.ok(wallKinds.has("screen") && wallKinds.has("tv"));
});

test("windows take the light's glass colour", () => {
  const day = wallSprite("back", "window", lightFor("day"));
  const night = wallSprite("back", "window", lightFor("night"));
  assert.ok(day.palette.includes(LIGHT.day.glass));
  assert.ok(night.palette.includes(LIGHT.night.glass));
  assert.ok(!night.palette.includes(LIGHT.day.glass));
});

test("the cat has every pose in four directions; e mirrors s", () => {
  const f = catFrames();
  for (const pose of ["sit", "walk", "loaf"]) {
    for (const d of ["n", "s", "e", "w"]) assert.ok(f[pose][d].length >= 1, `${pose} ${d}`);
  }
  const a = f.sit.s[0];
  const b = f.sit.e[0];
  for (let y = 0; y < a.h; y++) for (let x = 0; x < a.w; x++) assert.equal(a.px[y * a.w + x], b.px[y * b.w + (b.w - 1 - x)]);
});

test("rugs and the lamp glow are well-formed sprites", () => {
  for (const sp of [rugSprite(3, 2, "#a8584a"), rugSprite(3, 3, "#d9a95a", true), glowSprite(1.8)]) {
    assert.ok(sp.w > 0 && sp.h > 0);
    assert.equal(sp.px.length, sp.w * sp.h);
  }
});
