// node --test tests/ui : living office geometry (src/aicorp/ui/iso/geom.js).

import { test } from "node:test";
import assert from "node:assert/strict";

import { TILE_H, TILE_W, depthOf, facingOf, toCell, toScreen } from "../../src/aicorp/ui/iso/geom.js";

test("toCell inverts toScreen, anywhere inside the diamond", () => {
  for (let x = -2; x < 30; x++) {
    for (let y = -2; y < 30; y++) {
      const { sx, sy } = toScreen({ x, y });
      assert.deepEqual(toCell(sx, sy), { x, y });
      assert.deepEqual(toCell(sx + TILE_W / 4 - 1, sy), { x, y }, "right half");
      assert.deepEqual(toCell(sx, sy - TILE_H / 4 + 1), { x, y }, "upper half");
    }
  }
});

test("isometric 2:1: +x moves down-right, +y down-left", () => {
  const o = toScreen({ x: 0, y: 0 });
  assert.deepEqual(toScreen({ x: 1, y: 0 }), { sx: o.sx + TILE_W / 2, sy: o.sy + TILE_H / 2 });
  assert.deepEqual(toScreen({ x: 0, y: 1 }), { sx: o.sx - TILE_W / 2, sy: o.sy + TILE_H / 2 });
  assert.equal(TILE_W, TILE_H * 2);
});

test("facingOf names the four grid steps", () => {
  const c = { x: 5, y: 5 };
  assert.equal(facingOf(c, { x: 6, y: 5 }), "e");
  assert.equal(facingOf(c, { x: 4, y: 5 }), "w");
  assert.equal(facingOf(c, { x: 5, y: 6 }), "s");
  assert.equal(facingOf(c, { x: 5, y: 4 }), "n");
});

test("depth grows towards the viewer (x + y); z breaks ties", () => {
  assert.ok(depthOf(3, 4) > depthOf(4, 2));
  assert.ok(depthOf(0, 3) < depthOf(9, 2));
  assert.ok(depthOf(2, 3, 1) > depthOf(2, 3, 0));
  assert.equal(depthOf(1, 4), depthOf(4, 1));
});
