// node --test tests/ui : living office art data (src/aicorp/ui/iso/art.js).

import { test } from "node:test";
import assert from "node:assert/strict";

import {
  FURNITURE_KINDS, ICON_KINDS, WALL_KINDS, characterFrames, edgeSprite, furnitureSprite, iconSprite, tileSprite, wallSprite,
} from "../../src/aicorp/ui/iso/art.js";

function assertSprite(sp, label) {
  assert.ok(sp.w > 0 && sp.h > 0, `${label}: size`);
  assert.equal(sp.px.length, sp.w * sp.h, `${label}: px length`);
  assert.equal(sp.palette[0], "transparent", `${label}: palette[0]`);
  for (const i of sp.px) assert.ok(i < sp.palette.length, `${label}: index ${i} in palette`);
  assert.ok(Number.isFinite(sp.ox) && Number.isFinite(sp.oy), `${label}: anchor`);
}

test("every sprite is well formed", () => {
  for (const k of ["floor", "carpet", "wood", "tile"]) assertSprite(tileSprite(k, 0), `tile ${k}`);
  for (const side of ["back", "left"]) for (const k of WALL_KINDS) assertSprite(wallSprite(side, k), `wall ${side} ${k}`);
  for (const side of ["x", "y"]) assertSprite(edgeSprite(side), `edge ${side}`);
  for (const k of FURNITURE_KINDS) for (const w of [1, 2, 3]) assertSprite(furnitureSprite(k, { w, h: 1 }), `furniture ${k} ${w}`);
  for (const k of ICON_KINDS) assertSprite(iconSprite(k), `icon ${k}`);
  const frames = characterFrames("ada", "#3d6ee6");
  for (const [pose, dirs] of Object.entries(frames)) {
    for (const [dir, list] of Object.entries(dirs)) list.forEach((sp, i) => assertSprite(sp, `${pose} ${dir} ${i}`));
  }
});

test("characters have 4 directions and the planned frame counts", () => {
  const f = characterFrames("ada", "#3d6ee6");
  for (const dir of ["n", "s", "e", "w"]) {
    assert.equal(f.walk[dir].length, 4);
    assert.equal(f.type[dir].length, 2);
    assert.equal(f.stand[dir].length, 2);
    assert.equal(f.sit[dir].length, 1);
  }
});

test("characterFrames is deterministic per seed", () => {
  const a = characterFrames("grace", "#b2533f");
  const b = characterFrames("grace", "#b2533f");
  assert.deepEqual([...a.walk.s[1].px], [...b.walk.s[1].px]);
  assert.deepEqual(a.walk.s[1].palette, b.walk.s[1].palette);
});

test("different seeds look different", () => {
  const seeds = ["a", "b", "c", "d", "e", "f", "g", "h"];
  const looks = new Set(seeds.map((s) => characterFrames(s, "#2c7d99").stand.s[0].palette.join()));
  assert.ok(looks.size > 1, "all seeds share one palette");
});

test("the shirt colour is used", () => {
  assert.ok(characterFrames("ada", "#123456").stand.s[0].palette.includes("#123456"));
});

const mirrored = (a, b) => {
  assert.equal(a.w, b.w);
  for (let y = 0; y < a.h; y++) {
    for (let x = 0; x < a.w; x++) assert.equal(a.px[y * a.w + x], b.px[y * b.w + (b.w - 1 - x)]);
  }
};

test("isometric facings: e mirrors s (front views), n mirrors w (back views)", () => {
  const f = characterFrames("ada", "#3d6ee6");
  mirrored(f.walk.e[0], f.walk.s[0]);
  mirrored(f.walk.n[0], f.walk.w[0]);
  mirrored(f.type.n[1], f.type.w[1]);
  assert.notDeepEqual([...f.stand.s[0].px], [...f.stand.w[0].px], "front and back views differ");
});

test("a floor tile is a 32x16 diamond anchored at its centre", () => {
  const t = tileSprite("wood", 0);
  assert.deepEqual([t.w, t.h, t.ox, t.oy], [32, 16, 16, 8]);
  assert.equal(t.px[0], 0, "corner transparent");
  assert.notEqual(t.px[8 * 32 + 16], 0, "centre filled");
});

test("wider furniture footprints draw wider sprites", () => {
  assert.ok(furnitureSprite("shelf", { w: 2, h: 1 }).w > furnitureSprite("shelf", { w: 1, h: 1 }).w);
});
