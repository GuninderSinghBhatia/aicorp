// Geometry for the living office: a 2:1 isometric view of the grid. Pure.
//
// Cell (0, 0) is the back corner, at the top of the screen. +x runs down to the right,
// +y down to the left. A cell is a diamond TILE_W wide and TILE_H tall.

export const TILE_W = 32;
export const TILE_H = 16;
const HW = TILE_W / 2;
const HH = TILE_H / 2;

/** Screen position (unscaled pixels) of a cell's centre. Fractional cells are fine. */
export function toScreen(cell) {
  return { sx: (cell.x - cell.y) * HW, sy: (cell.x + cell.y) * HH + HH };
}

/** The cell under a screen point (inverse of toScreen). */
export function toCell(sx, sy) {
  const a = sx / HW;
  const b = sy / HH;
  return { x: Math.floor((a + b) / 2), y: Math.floor((b - a) / 2) };
}

/** Facing for one step from `from` to `to`, in grid terms: e (+x, front-right on screen),
 *  w (-x, back-left), s (+y, front-left), n (-y, back-right). */
export function facingOf(from, to) {
  const dx = to.x - from.x;
  const dy = to.y - from.y;
  if (Math.abs(dx) >= Math.abs(dy)) return dx >= 0 ? "e" : "w";
  return dy >= 0 ? "s" : "n";
}

/** Draw order key: nearer the viewer (larger x + y) is drawn later; z breaks ties. For a
 *  piece of furniture pass its footprint's centre cell. */
export function depthOf(x, y, z = 0) {
  return (x + y) * 10 + z;
}
