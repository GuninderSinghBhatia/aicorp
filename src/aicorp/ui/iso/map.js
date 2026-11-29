// The living office's floor plan, built from the org. Pure: no DOM.
//
// A straight-on grid: x runs right, y runs down the screen (towards the viewer). The back
// wall stands above row 0; the side walls left of column 0 and right of the last column,
// with the door in the left wall. Furniture blocks its cells; every seat is a walkable
// cell next to its desk. Rows beyond what the company needs (minRows) become lobby floor,
// so the office can fill the shape of the screen.

import { seatingPlan } from "../office.js";

export const DIRS = { e: [1, 0], w: [-1, 0], s: [0, 1], n: [0, -1] };

const COLS = 40;
const DOOR_Y = 7;
const TEAM_TOP = 8;
const TEAM_W = 9;
const TEAMS_PER_BAND = 4;
const DESKS_PER_ROW = 4;

/** A key that changes only when who sits where would change. */
export function layoutKey(agents) {
  return Object.values(agents)
    .map((a) => `${a.id}|${a.team}|${a.protected ? 1 : 0}|${a.role === "ceo" ? 1 : 0}`)
    .sort()
    .join(";");
}

/** The office map for these agents. opts.minRows: grow the floor to at least this many
 *  rows (the scene asks for enough to fill the screen). */
export function buildMap(agents, { minRows = 0 } = {}) {
  const furniture = [];
  const areas = [];
  const desks = {};
  const hotspots = [];

  const all = Object.values(agents);
  const ceo = all.find((a) => a.role === "ceo") || null;
  const rest = {};
  for (const a of all) if (a !== ceo) rest[a.id] = a;
  const { teams, annex } = seatingPlan(rest);

  const area = (id, label, x, y, w, h, floor) => areas.push({ id, label, x, y, w, h, floor });
  const place = (kind, x, y, w = 1, h = 1, extra = {}) => furniture.push({ kind, x, y, w, h, ...extra });

  // ---- top band, under the back wall
  area("ceo", "CEO office", 0, 0, 8, 7, "wood");
  place("kanban", 1, 0, 2, 1);
  hotspots.push({ kind: "kanban", x: 1, y: 0, w: 2, h: 1 });
  place("ceo_desk", 3, 3, 2, 1, { id: ceo ? ceo.id : "ceo" });
  if (ceo) desks[ceo.id] = { x: 4, y: 4, facing: "n" };
  place("desk", 6, 3, 1, 1, { id: "owner" });
  const ownerSeat = { x: 6, y: 4, facing: "n" };
  hotspots.push({ kind: "owner", x: 6, y: 3, w: 1, h: 2 });
  place("plant", 7, 0);
  place("plant", 0, 6);

  area("meeting", "Meeting room", 9, 0, 9, 7, "carpet");
  place("meeting_table", 12, 2, 3, 2);
  place("memo_board", 16, 0, 2, 1);
  hotspots.push({ kind: "memo_board", x: 16, y: 0, w: 2, h: 1 });
  hotspots.push({ kind: "meeting", x: 9, y: 0, w: 9, h: 7 });
  const meetingSeats = [
    { x: 11, y: 2, facing: "e" }, { x: 11, y: 3, facing: "e" },
    { x: 15, y: 2, facing: "w" }, { x: 15, y: 3, facing: "w" },
    { x: 12, y: 1, facing: "s" }, { x: 14, y: 1, facing: "s" },
    { x: 12, y: 4, facing: "n" }, { x: 14, y: 4, facing: "n" },
  ];
  place("plant", 9, 0);

  const annexRows = Math.max(1, Math.ceil(annex.length / 3));
  const indH = Math.max(7, annexRows * 3 + 2);
  area("independent", "Independent: tester and HR", 19, 0, 8, indH, "tile");
  annex.forEach((a, i) => {
    const dx = 20 + (i % 3) * 2;
    const dy = 2 + Math.floor(i / 3) * 3;
    place("desk", dx, dy, 1, 1, { id: a.id });
    desks[a.id] = { x: dx, y: dy + 1, facing: "n" };
  });

  area("break", "Break room", 28, 0, 7, 7, "wood");
  place("sofa", 29, 1, 2, 1);
  place("coffee", 33, 0);
  place("plant", 34, 6);
  const breakSpots = [
    { x: 29, y: 2, facing: "s" }, { x: 30, y: 2, facing: "s" },
    { x: 33, y: 1, facing: "n" }, { x: 31, y: 3, facing: "w" },
    { x: 29, y: 4, facing: "e" }, { x: 32, y: 4, facing: "n" },
    { x: 33, y: 3, facing: "s" }, { x: 30, y: 5, facing: "e" },
  ];

  area("server", "Sandbox servers", 36, 0, 4, 7, "tile");
  place("rack", 37, 1, 1, 1, { id: "rack0" });
  place("rack", 37, 3, 1, 1, { id: "rack1" });

  // ---- team areas: bands of up to 4 areas, 4 desks wide, growing downward
  let bandTop = Math.max(TEAM_TOP, indH + 1);
  let rowsUsed = bandTop + 4;
  for (let b = 0; b < teams.length; b += TEAMS_PER_BAND) {
    const band = teams.slice(b, b + TEAMS_PER_BAND);
    let bandH = 0;
    band.forEach(({ team, agents: members }, i) => {
      const ax = i * (TEAM_W + 1);
      const h = Math.ceil(members.length / DESKS_PER_ROW) * 3 + 1;
      bandH = Math.max(bandH, h);
      area(`team:${team}`, team, ax, bandTop, TEAM_W, h, "floor");
      members.forEach((a, k) => {
        const dx = ax + 1 + (k % DESKS_PER_ROW) * 2;
        const dy = bandTop + 1 + Math.floor(k / DESKS_PER_ROW) * 3;
        place("desk", dx, dy, 1, 1, { id: a.id });
        desks[a.id] = { x: dx, y: dy + 1, facing: "n" };
      });
    });
    bandTop += bandH + 1;
    rowsUsed = Math.max(rowsUsed, bandTop);
  }
  const rows = Math.max(rowsUsed, TEAM_TOP + 5, minRows);
  if (rows - rowsUsed >= 2) {
    // lobby plants so a tall screen's extra floor is not bare
    place("plant", 0, rows - 1);
    place("plant", COLS - 1, rows - 1);
  }

  // ---- grids
  const floorKind = [];
  const blocked = [];
  for (let y = 0; y < rows; y++) {
    floorKind.push(new Array(COLS).fill("floor"));
    blocked.push(new Array(COLS).fill(false));
  }
  for (const a of areas) {
    for (let y = a.y; y < a.y + a.h && y < rows; y++) {
      for (let x = a.x; x < a.x + a.w && x < COLS; x++) floorKind[y][x] = a.floor;
    }
  }
  for (const f of furniture) {
    for (let y = f.y; y < f.y + f.h; y++) for (let x = f.x; x < f.x + f.w; x++) blocked[y][x] = true;
  }

  const walls = [];
  for (let x = 0; x < COLS; x++) walls.push({ x, y: -1, side: "back", kind: x % 5 === 2 ? "window" : "plain" });
  walls.push({ x: -1, y: -1, side: "left", kind: "corner" }, { x: COLS, y: -1, side: "right", kind: "corner" });
  for (let y = 0; y < rows; y++) {
    walls.push({ x: -1, y, side: "left", kind: y === DOOR_Y ? "door" : "plain" });
    walls.push({ x: COLS, y, side: "right", kind: "plain" });
  }

  const entrance = { x: 0, y: DOOR_Y };
  return {
    cols: COLS, rows, floor: floorKind, walls, furniture, blocked, areas, desks,
    meetingSeats, breakSpots, entrance, exit: { ...entrance }, ownerSeat, hotspots,
  };
}
