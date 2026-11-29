// Geometry for the living office: a straight-on grid seen from a little above (the
// classic handheld-RPG view). Pure.

export const TILE = 16;

/** Screen position (unscaled pixels) of a cell's centre; cell (0, 0) spans 0..16. */
export function toScreen(cell, tile = TILE) {
  return { sx: (cell.x + 0.5) * tile, sy: (cell.y + 0.5) * tile };
}

/** The cell under a screen point (inverse of toScreen). */
export function toCell(sx, sy, tile = TILE) {
  return { x: Math.floor(sx / tile), y: Math.floor(sy / tile) };
}

/** Facing for one step from `from` to `to`: e (+x), w (-x), s (+y, towards the viewer),
 *  n (-y, away). */
export function facingOf(from, to) {
  const dx = to.x - from.x;
  const dy = to.y - from.y;
  if (Math.abs(dx) >= Math.abs(dy)) return dx >= 0 ? "e" : "w";
  return dy >= 0 ? "s" : "n";
}

/** Draw order key: lower on the screen is nearer, drawn later; z breaks ties. */
export function depthOf(x, y, z = 0) {
  return y * 10 + z;
}
