// node --test tests/ui : pathfinding (iso/path.js).

import { test } from "node:test";
import assert from "node:assert/strict";

import { findPath } from "../../src/aicorp/ui/iso/path.js";

const grid = (w, h, walls = []) => {
  const g = Array.from({ length: h }, () => new Array(w).fill(false));
  for (const [x, y] of walls) g[y][x] = true;
  return g;
};

test("a straight path has manhattan distance + 1 cells and both ends", () => {
  const p = findPath(grid(10, 10), { x: 1, y: 1 }, { x: 6, y: 4 });
  assert.equal(p.length, 5 + 3 + 1);
  assert.deepEqual(p[0], { x: 1, y: 1 });
  assert.deepEqual(p.at(-1), { x: 6, y: 4 });
  for (let i = 1; i < p.length; i++) {
    assert.equal(Math.abs(p[i].x - p[i - 1].x) + Math.abs(p[i].y - p[i - 1].y), 1, "4-neighbour steps");
  }
});

test("goes around a wall", () => {
  const walls = [[3, 0], [3, 1], [3, 2], [3, 3]];
  const g = grid(6, 6, walls);
  const p = findPath(g, { x: 0, y: 0 }, { x: 5, y: 0 });
  assert.ok(p);
  for (const c of p) assert.equal(g[c.y][c.x], false);
  assert.ok(p.some((c) => c.x === 3 && c.y >= 4), "passes below the wall");
});

test("null when the target is walled in or blocked", () => {
  const g = grid(5, 5, [[2, 1], [1, 2], [3, 2], [2, 3]]);
  assert.equal(findPath(g, { x: 0, y: 0 }, { x: 2, y: 2 }), null);
  assert.equal(findPath(g, { x: 0, y: 0 }, { x: 2, y: 1 }), null);
});

test("null when a cell is out of bounds", () => {
  assert.equal(findPath(grid(3, 3), { x: 0, y: 0 }, { x: 9, y: 9 }), null);
});

test("from equals to gives a one-cell path", () => {
  assert.deepEqual(findPath(grid(3, 3), { x: 1, y: 1 }, { x: 1, y: 1 }), [{ x: 1, y: 1 }]);
});
