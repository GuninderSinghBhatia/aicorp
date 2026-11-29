// node --test tests/ui : living office art data (src/aicorp/ui/iso/art.js).

import { test } from "node:test";
import assert from "node:assert/strict";

import {
  FURNITURE_KINDS, ICON_KINDS, characterFrames, furnitureSprite, iconSprite, tileSprite, wallSprite,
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
  for (const k of ["plain", "window"]) assertSprite(wallSprite("back", k), `wall back ${k}`);
  for (const k of ["plain", "door"]) assertSprite(wallSprite("side", k), `wall side ${k}`);
  for (const k of FURNITURE_KINDS) assertSprite(furnitureSprite(k), `furniture ${k}`);
  for (const k of ICON_KINDS) assertSprite(iconSprite(k), `icon ${k}`);
  const frames = characterFrames("ada", "#3d6ee6");
  for (const [pose, dirs] of Object.entries(frames)) {
    for (const [dir, list] of Object.entries(dirs)) list.forEach((sp, i) => assertSprite(sp, `${pose} ${dir} ${i}`));
  }
});

test("side views differ from front views", () => {
  const f = characterFrames("ada", "#3d6ee6");
  assert.notDeepEqual([...f.stand.e[0].px], [...f.stand.s[0].px]);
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

test("walking left is the mirror image of walking right", () => {
  const f = characterFrames("ada", "#3d6ee6");
  const se = f.walk.e[0];
  const sw = f.walk.w[0];
  for (let y = 0; y < se.h; y++) {
    for (let x = 0; x < se.w; x++) assert.equal(se.px[y * se.w + x], sw.px[y * sw.w + (sw.w - 1 - x)]);
  }
});
