// Grid pathfinding for the living office (A*, 4 neighbours). Pure.

const STEPS = [[1, 0], [-1, 0], [0, 1], [0, -1]];

/** Shortest walkable path from `from` to `to`, both ends included, or null when `to` is
 *  blocked, out of bounds or unreachable. `from` may be blocked (an agent standing where
 *  furniture just appeared still gets out). */
export function findPath(blocked, from, to) {
  const rows = blocked.length;
  const cols = rows ? blocked[0].length : 0;
  const ok = (x, y) => x >= 0 && y >= 0 && x < cols && y < rows;
  if (!ok(from.x, from.y) || !ok(to.x, to.y) || blocked[to.y][to.x]) return null;
  if (from.x === to.x && from.y === to.y) return [{ x: from.x, y: from.y }];

  const id = (x, y) => y * cols + x;
  const h = (x, y) => Math.abs(x - to.x) + Math.abs(y - to.y);
  const g = new Map([[id(from.x, from.y), 0]]);
  const came = new Map();
  // the maps are small (at most ~40x40): a sorted array is enough for the open list
  const open = [{ x: from.x, y: from.y, f: h(from.x, from.y) }];
  const closed = new Set();
  while (open.length) {
    open.sort((a, b) => a.f - b.f);
    const cur = open.shift();
    const cid = id(cur.x, cur.y);
    if (closed.has(cid)) continue;
    if (cur.x === to.x && cur.y === to.y) {
      const path = [{ x: cur.x, y: cur.y }];
      let k = cid;
      while (came.has(k)) {
        k = came.get(k);
        path.push({ x: k % cols, y: Math.floor(k / cols) });
      }
      return path.reverse();
    }
    closed.add(cid);
    for (const [dx, dy] of STEPS) {
      const nx = cur.x + dx;
      const ny = cur.y + dy;
      if (!ok(nx, ny) || blocked[ny][nx]) continue;
      const nid = id(nx, ny);
      if (closed.has(nid)) continue;
      const ng = g.get(cid) + 1;
      if (ng < (g.get(nid) ?? Infinity)) {
        g.set(nid, ng);
        came.set(nid, cid);
        open.push({ x: nx, y: ny, f: ng + h(nx, ny) });
      }
    }
  }
  return null;
}
