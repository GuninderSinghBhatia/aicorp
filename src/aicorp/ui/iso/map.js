// The living office's floor plan, built from the org. Pure: no DOM.
//
// A grid seen isometrically (iso/geom.js): cell (0, 0) is the back corner. Two walls stand
// on the back edges: "back" along row -1 and "left" along column -1 (with the door). The
// front edges are open (a cutaway). Furniture blocks its cells; every seat is a walkable
// cell next to its desk. Rooms line the back walls, teams fill the front, so the floor
// stays roughly square however many teams there are.

import { seatingPlan } from "../office.js";

export const DIRS = { e: [1, 0], w: [-1, 0], s: [0, 1], n: [0, -1] };

const COLS = 28;
const BAND_H = 7; // the rooms along the back wall
const DOOR_Y = 7; // the corridor in front of them, with the door at its left end
const TEAM_X = 9;
const TEAM_W = 9;
const TEAMS_PER_BAND = 2;
const DESKS_PER_ROW = 4;
const MIN_ROWS = 15;

/** A key that changes only when who sits where would change. */
export function layoutKey(agents) {
  return Object.values(agents)
    .map((a) => `${a.id}|${a.team}|${a.protected ? 1 : 0}|${a.role === "ceo" ? 1 : 0}`)
    .sort()
    .join(";");
}

/** The office map for these agents. */
export function buildMap(agents) {
  const furniture = [];
  const areas = [];
  const desks = {};
  const hotspots = [];
  const rugs = []; // flat, never block: {x, y, w, h, color, round}

  const all = Object.values(agents);
  const ceo = all.find((a) => a.role === "ceo") || null;
  const rest = {};
  for (const a of all) if (a !== ceo) rest[a.id] = a;
  const { teams, annex } = seatingPlan(rest);

  const area = (id, label, x, y, w, h, floor) => areas.push({ id, label, x, y, w, h, floor });
  const place = (kind, x, y, w = 1, h = 1, extra = {}) => furniture.push({ kind, x, y, w, h, ...extra });
  const rug = (x, y, w, h, color, round = false) => rugs.push({ x, y, w, h, color, round });

  // ---- rooms along the back wall
  area("ceo", "CEO office", 0, 0, 9, BAND_H, "wood");
  place("kanban", 1, 0, 2, 1);
  hotspots.push({ kind: "kanban", x: 1, y: 0, w: 2, h: 1 });
  place("shelf", 4, 0, 2, 1);
  place("ceo_desk", 3, 3, 2, 1, { id: ceo ? ceo.id : "ceo" });
  if (ceo) desks[ceo.id] = { x: 4, y: 4, facing: "n" };
  place("desk", 6, 3, 1, 1, { id: "owner" });
  const ownerSeat = { x: 6, y: 4, facing: "n" };
  hotspots.push({ kind: "owner", x: 6, y: 3, w: 1, h: 2 });
  place("plant", 8, 0);
  place("plant", 0, 6);
  place("lamp", 0, 0);
  place("filing", 7, 0);
  place("bin", 7, 3);
  rug(2, 2, 5, 3, "#a8584a");

  area("meeting", "Meeting room", 9, 0, 10, BAND_H, "carpet");
  place("meeting_table", 12, 2, 3, 2);
  place("memo_board", 16, 0, 2, 1);
  hotspots.push({ kind: "memo_board", x: 16, y: 0, w: 2, h: 1 });
  hotspots.push({ kind: "meeting", x: 9, y: 0, w: 10, h: BAND_H });
  const meetingSeats = [
    { x: 11, y: 2, facing: "e" }, { x: 11, y: 3, facing: "e" },
    { x: 15, y: 2, facing: "w" }, { x: 15, y: 3, facing: "w" },
    { x: 12, y: 1, facing: "s" }, { x: 14, y: 1, facing: "s" },
    { x: 12, y: 4, facing: "n" }, { x: 14, y: 4, facing: "n" },
  ];
  place("plant", 9, 0);
  place("plant", 18, 6);
  rug(11, 1, 5, 4, "#5a6aa8");

  area("break", "Break room", 19, 0, 9, BAND_H, "wood");
  place("sofa", 20, 1, 2, 1);
  place("coffee_table", 21, 3);
  place("coffee", 24, 0);
  place("vending", 25, 0);
  place("cooler", 26, 0);
  place("plant", 27, 6);
  place("fridge", 27, 0);
  place("arcade", 27, 3);
  place("beanbag", 25, 5, 1, 1, { color: "#5f9a52" });
  place("beanbag", 26, 5, 1, 1, { color: "#d9a03a" });
  place("lamp", 19, 6);
  rug(20, 2, 3, 3, "#d9a95a", true);
  const breakSpots = [
    { x: 20, y: 2, facing: "s" }, { x: 21, y: 2, facing: "s" },
    { x: 24, y: 1, facing: "n" }, { x: 22, y: 3, facing: "w" },
    { x: 20, y: 4, facing: "e" }, { x: 23, y: 4, facing: "n" },
    { x: 24, y: 3, facing: "s" }, { x: 21, y: 5, facing: "e" },
  ];

  // ---- the left column, in front of the corridor: the independent annex, then servers
  const top = DOOR_Y + 1;
  const annexRows = Math.max(1, Math.ceil(annex.length / 3));
  const indH = Math.max(6, annexRows * 3 + 2);
  area("independent", "Independent: tester and HR", 0, top, 8, indH, "tile");
  place("aquarium", 0, top);
  annex.forEach((a, i) => {
    const dx = 1 + (i % 3) * 2;
    const dy = top + 2 + Math.floor(i / 3) * 3;
    place("desk", dx, dy, 1, 1, { id: a.id });
    desks[a.id] = { x: dx, y: dy + 1, facing: "n" };
  });
  place("shelf", 5, top, 2, 1);
  place("lamp", 7, top);

  const srvY = top + indH + 1;
  area("server", "Sandbox servers", 0, srvY, 8, 5, "tile");
  place("rack", 2, srvY + 1, 1, 1, { id: "rack0" });
  place("rack", 4, srvY + 1, 1, 1, { id: "rack1" });
  place("plant", 7, srvY + 4);
  place("printer", 6, srvY + 1);

  // ---- team areas: bands of two areas, four desks wide, growing towards the viewer
  let bandTop = top;
  for (let b = 0; b < teams.length; b += TEAMS_PER_BAND) {
    const band = teams.slice(b, b + TEAMS_PER_BAND);
    let bandH = 0;
    band.forEach(({ team, agents: members }, i) => {
      const ax = TEAM_X + i * (TEAM_W + 1);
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
  }
  const rows = Math.max(bandTop, srvY + 6, MIN_ROWS);
  place("plant", COLS - 1, rows - 1);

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
  for (let x = 0; x < COLS; x++) walls.push({ x, y: -1, side: "back", kind: x === 7 ? "clock" : x === 23 ? "picture" : x === 13 ? "screen" : x === 21 ? "tv" : x % 4 === 2 ? "window" : "plain" });
  for (let y = 0; y < rows; y++) {
    walls.push({ x: -1, y, side: "left", kind: y === DOOR_Y ? "door" : y === 12 ? "picture" : y % 4 === 2 ? "window" : "plain" });
  }

  const entrance = { x: 0, y: DOOR_Y };
  return {
    cols: COLS, rows, floor: floorKind, walls, furniture, rugs, blocked, areas, desks,
    meetingSeats, breakSpots, entrance, exit: { ...entrance }, ownerSeat, hotspots,
  };
}
