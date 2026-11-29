// Living office art, drawn in code (no image files). Pure: every function returns Sprite
// data; iso/scene.js turns it into canvases once and caches them.
//
// The view is a straight-on grid seen from a little above (16 px tiles): furniture shows
// its top and its front face; characters face s (towards the viewer), n (away), e or w.
//
// Sprite = {w, h, ox, oy, px: Uint8Array, palette: string[]}: px[y*w+x] indexes palette,
// 0 is transparent, (ox, oy) is the anchor: the ground point the sprite stands on.

import { HAIR, SKIN, SKIN_SHADE, lookFor } from "../sprites.js";

export const TILE_PX = 16;
export const WALL_H = 40;
export const FURNITURE_KINDS = [
  "desk", "ceo_desk", "chair", "meeting_table", "sofa", "coffee", "plant", "rack", "kanban",
  "memo_board", "clock", "door_frame", "light",
];
export const ICON_KINDS = ["working", "blocked", "meeting", "idle", "memo", "pass", "fail", "alarm"];

const INK = "#1d1b2f";

// ------------------------------------------------------------------ raster

/** A tiny paletted raster. Colours are registered on first use. */
class Raster {
  constructor(w, h) {
    this.w = w;
    this.h = h;
    this.px = new Uint8Array(w * h);
    this.palette = ["transparent"];
    this.index = new Map();
  }

  c(color) {
    if (color === null || color === undefined || color === "transparent") return 0;
    let i = this.index.get(color);
    if (i === undefined) {
      i = this.palette.length;
      this.palette.push(color);
      this.index.set(color, i);
    }
    return i;
  }

  set(x, y, color) {
    x = Math.round(x);
    y = Math.round(y);
    if (x < 0 || y < 0 || x >= this.w || y >= this.h) return;
    this.px[y * this.w + x] = this.c(color);
  }

  rect(x, y, w, h, color) {
    for (let j = 0; j < h; j++) for (let i = 0; i < w; i++) this.set(x + i, y + j, color);
  }

  /** Recolour every filled pixel that touches transparency (crisp pixel-art outline). */
  outline(color) {
    const ci = this.c(color);
    const src = this.px.slice();
    const at = (x, y) => (x < 0 || y < 0 || x >= this.w || y >= this.h ? 0 : src[y * this.w + x]);
    for (let y = 0; y < this.h; y++) {
      for (let x = 0; x < this.w; x++) {
        if (src[y * this.w + x] && (!at(x - 1, y) || !at(x + 1, y) || !at(x, y - 1) || !at(x, y + 1))) {
          this.px[y * this.w + x] = ci;
        }
      }
    }
  }

  sprite(ox, oy) {
    return { w: this.w, h: this.h, ox, oy, px: this.px, palette: this.palette };
  }
}

function shade(hex, f) {
  const n = parseInt(hex.slice(1), 16);
  const ch = (v) => Math.max(0, Math.min(255, Math.round(v * f)));
  const r = ch((n >> 16) & 255);
  const g = ch((n >> 8) & 255);
  const b = ch(n & 255);
  return `#${((r << 16) | (g << 8) | b).toString(16).padStart(6, "0")}`;
}

const cache = new Map();
function cached(key, make) {
  if (!cache.has(key)) cache.set(key, make());
  return cache.get(key);
}

// ------------------------------------------------------------------ boxes (3/4 view)

/** A box standing on the ground at bottom-left (x0, ground): top face d px deep, front
 *  face h px tall. Returns the front face rectangle {x, y, w, h} and the top's y. */
function box(r, x0, ground, w, d, h, color, top) {
  r.rect(x0, ground - h - d, w, d, top || color);
  r.rect(x0, ground - h, w, h, shade(color, 0.72));
  r.rect(x0, ground - h - d, w, 1, shade(top || color, 1.12)); // a light back edge
  return { x: x0, y: ground - h, w, h, topY: ground - h - d };
}

/** A canvas for something w px wide whose tallest part rises `tall` px; anchor at the
 *  ground front-centre. */
function frame(w, tall) {
  const r = new Raster(w + 2, tall + 2);
  return { r, x0: 1, ground: tall + 1, done: () => r.sprite(Math.floor((w + 2) / 2), tall + 1) };
}

// ------------------------------------------------------------------ tiles and walls

const TILE_COLORS = {
  floor: ["#cdb892", "#c4ae87"],
  carpet: ["#6f7fb8", "#6878b0"],
  wood: ["#b98a5a", "#b08254"],
  tile: ["#dcd6c8", "#d2cbbb"],
};

/** One 16x16 floor tile. variant 0/1 alternates for a checker. */
export function tileSprite(kind, variant = 0) {
  return cached(`tile:${kind}:${variant & 1}`, () => {
    const cols = TILE_COLORS[kind] || TILE_COLORS.floor;
    const base = cols[variant & 1];
    const r = new Raster(TILE_PX, TILE_PX);
    r.rect(0, 0, 16, 16, base);
    r.rect(0, 15, 16, 1, shade(base, 0.9));
    r.rect(15, 0, 1, 16, shade(base, 0.93));
    if (kind === "wood") {
      r.rect(0, 7, 16, 1, shade(base, 0.86));
      r.rect(variant & 1 ? 4 : 10, 0, 1, 7, shade(base, 0.86));
      r.rect(variant & 1 ? 12 : 6, 8, 1, 7, shade(base, 0.86));
    } else if (kind === "carpet") {
      r.set(4, 4, shade(base, 1.12));
      r.set(11, 10, shade(base, 1.12));
    } else if (kind === "floor") {
      r.set(3 + (variant & 1) * 7, 5, shade(base, 0.94));
    }
    return r.sprite(0, 0);
  });
}

const WALL = "#7f8ac0";
const WALL_TOP = "#3c4266";

/** Wall pieces. "back": one cell of the back wall's face (16 wide, WALL_H tall, anchor at
 *  its bottom-left); kind plain|window. "side": a side wall seen from above (8 wide, one
 *  cell tall, anchor at its bottom-left); kind plain|door|corner (corner: WALL_H tall). */
export function wallSprite(side, kind = "plain") {
  return cached(`wall:${side}:${kind}`, () => {
    if (side === "back") {
      const r = new Raster(16, WALL_H);
      r.rect(0, 0, 16, 4, WALL_TOP);
      r.rect(0, 4, 16, WALL_H - 4, WALL);
      for (let x = 0; x < 16; x += 8) r.rect(x, 4, 1, WALL_H - 8, shade(WALL, 0.92));
      r.rect(0, WALL_H - 4, 16, 4, "#2b2f4d"); // baseboard
      if (kind === "window") {
        r.rect(2, 10, 12, 16, INK);
        r.rect(3, 11, 10, 14, "#bfe3f5");
        r.rect(3, 11, 5, 6, "#e8f6fc");
        r.rect(8, 11, 1, 14, INK);
      }
      return r.sprite(0, WALL_H);
    }
    const tall = kind === "corner" ? WALL_H : 16;
    const r = new Raster(8, tall);
    r.rect(0, 0, 8, tall, WALL_TOP);
    r.rect(0, 0, 1, tall, shade(WALL_TOP, 1.3));
    if (kind === "door") {
      r.rect(0, 2, 8, 12, "#8a5a35");
      r.rect(2, 7, 1, 2, "#ffd84a");
    }
    return r.sprite(0, tall);
  });
}

// ------------------------------------------------------------------ furniture

const SCREEN = {
  working: "#7be3a0", idle: "#93a6e0", blocked: "#ff7a7a", off: "#3d3b50", meeting: "#93a6e0",
};

function monitor(r, cx, desk, opts) {
  const m = box(r, cx - 5, desk.topY + 4, 10, 2, 9, "#2b2a38");
  r.rect(m.x + 1, m.y + 1, m.w - 2, m.h - 3, SCREEN[opts.screen] || SCREEN.idle);
  r.rect(cx - 1, desk.topY + 4, 2, 1, "#2b2a38");
}

function furniture(kind, opts) {
  switch (kind) {
    case "desk": {
      const f = frame(14, 24);
      const d = box(f.r, f.x0, f.ground, 14, 8, 9, "#b98a5a", "#c99a68");
      monitor(f.r, f.x0 + 7, d, opts);
      f.r.outline(INK);
      return f.done();
    }
    case "ceo_desk": {
      const f = frame(30, 26);
      const d = box(f.r, f.x0, f.ground, 30, 10, 10, "#6b3f24", "#7d4d2e");
      monitor(f.r, f.x0 + 20, d, opts);
      f.r.rect(f.x0 + 4, d.topY + 4, 6, 3, "#f6f1e4"); // papers
      f.r.outline(INK);
      return f.done();
    }
    case "chair": {
      const f = frame(10, 9);
      box(f.r, f.x0, f.ground, 10, 5, 4, "#4b4866");
      f.r.outline(INK);
      return f.done();
    }
    case "meeting_table": {
      const f = frame(44, 30);
      box(f.r, f.x0, f.ground, 44, 20, 8, "#5d8a2e", "#7ba84a");
      f.r.outline(INK);
      return f.done();
    }
    case "sofa": {
      const f = frame(30, 18);
      box(f.r, f.x0, f.ground - 6, 30, 3, 10, "#b2533f");
      box(f.r, f.x0, f.ground, 30, 6, 6, "#c96a52");
      f.r.rect(f.x0, f.ground - 14, 3, 14, "#a14a37");
      f.r.rect(f.x0 + 27, f.ground - 14, 3, 14, "#a14a37");
      f.r.outline(INK);
      return f.done();
    }
    case "coffee": {
      const f = frame(10, 26);
      const c = box(f.r, f.x0, f.ground, 10, 5, 20, "#9aa0bd", "#c4c8dc");
      f.r.rect(c.x + 2, c.y + 3, 2, 2, "#d7303a");
      f.r.rect(c.x + 2, c.y + 10, 6, 6, "#2b2a38");
      f.r.rect(c.x + 4, c.y + 13, 2, 3, "#f6f1e4");
      f.r.outline(INK);
      return f.done();
    }
    case "plant": {
      const f = frame(12, 22);
      const p = box(f.r, f.x0 + 2, f.ground, 8, 3, 7, "#c08552");
      const cx = f.x0 + 6;
      const top = p.topY;
      f.r.rect(cx - 5, top - 6, 10, 5, "#3f8a3a");
      f.r.rect(cx - 3, top - 10, 6, 5, "#3f8a3a");
      f.r.rect(cx - 2, top - 8, 3, 3, "#6bbf5a");
      f.r.rect(cx - 4, top - 4, 2, 2, "#6bbf5a");
      f.r.outline(INK);
      return f.done();
    }
    case "rack": {
      const f = frame(12, 34);
      const c = box(f.r, f.x0, f.ground, 12, 4, 28, "#2b2a38", "#3d3b50");
      const on = Math.max(0, Math.min(4, opts.on | 0));
      for (let i = 0; i < 4; i++) {
        const y = c.y + 3 + i * 6;
        f.r.rect(c.x + 1, y, 10, 4, "#15161f");
        const lit = i < on ? "#5be38d" : "#3d3b50";
        f.r.set(c.x + 2, y + 1, lit);
        f.r.set(c.x + 4, y + 1, lit);
      }
      f.r.outline(INK);
      return f.done();
    }
    case "kanban":
    case "memo_board": {
      const memo = kind === "memo_board";
      const f = frame(28, 30);
      f.r.rect(f.x0 + 3, f.ground - 6, 2, 6, "#4b4866");
      f.r.rect(f.x0 + 23, f.ground - 6, 2, 6, "#4b4866");
      const b = box(f.r, f.x0, f.ground - 6, 28, 2, 22, memo ? "#c08552" : "#e9e2cf", "#8a5a35");
      f.r.rect(b.x + 1, b.y + 1, b.w - 2, b.h - 2, memo ? "#a8744a" : "#f6f1e4");
      const notes = memo ? ["#ffd84a", "#f6f1e4", "#9db8ff", "#ffd84a", "#f6f1e4"]
        : ["#ffd84a", "#9db8ff", "#7be3a0", "#ffd84a", "#ff9a8a", "#9db8ff"];
      const count = Math.min(notes.length, Math.max(0, opts.count ?? notes.length));
      for (let i = 0; i < count; i++) {
        f.r.rect(b.x + 3 + (i % 3) * 8, b.y + 3 + Math.floor(i / 3) * 8, 5, 5, notes[i]);
      }
      if (!memo) for (const x of [9, 18]) f.r.rect(b.x + x, b.y + 2, 1, b.h - 4, "#d6c9aa");
      f.r.outline(INK);
      return f.done();
    }
    case "clock": {
      const r = new Raster(9, 9);
      r.rect(1, 1, 7, 7, "#f6f1e4");
      r.rect(4, 2, 1, 3, INK);
      r.rect(4, 4, 2, 1, INK);
      r.outline(INK);
      return r.sprite(4, 8);
    }
    case "door_frame": {
      const f = frame(16, 30);
      box(f.r, f.x0, f.ground, 16, 2, 28, "#6b3f24");
      f.r.outline(INK);
      return f.done();
    }
    case "light": {
      const r = new Raster(9, 7);
      r.rect(1, 2, 7, 4, opts.on ? "#ff4a4a" : "#8f1c25");
      r.rect(0, 6, 9, 1, "#2b2a38");
      r.outline(INK);
      return r.sprite(4, 6);
    }
    default:
      throw new Error(`unknown furniture kind ${kind}`);
  }
}

/** A piece of furniture, anchored at its ground front-centre. opts: desk/ceo_desk
 *  {screen}, rack {on}, boards {count}, door_frame {open}, light {on}. */
export function furnitureSprite(kind, opts = {}) {
  return cached(`furn:${kind}:${JSON.stringify(opts)}`, () => furniture(kind, opts));
}

// ------------------------------------------------------------------ characters

// Keys: k ink, h hair, s skin, S skin shade, e eye, t shirt, T shirt shade, p trousers,
// P trouser shade, b shoes, C cap (shirt shade), . transparent. 12 x 20, feet on the last row.
const HEAD = {
  s: {
    short: ["....kkkk....", "...khhhhk...", "..khhhhhhk..", "..khhhhhhk..", "..khsssshk.."],
    long: ["....kkkk....", "...khhhhk...", "..khhhhhhk..", ".khhhhhhhhk.", ".khhssssshk."],
    bun: ["....khhk....", "...khhhhk...", "..khhhhhhk..", "..khhhhhhk..", "..khsssshk.."],
    cap: ["....kkkk....", "...kCCCCk...", "..kCCCCCCk..", ".kkkkkkkkkk.", "..kssssssk.."],
  },
  n: {
    short: ["....kkkk....", "...khhhhk...", "..khhhhhhk..", "..khhhhhhk..", "..khhhhhhk.."],
    long: ["....kkkk....", "...khhhhk...", "..khhhhhhk..", ".khhhhhhhhk.", ".khhhhhhhhk."],
    bun: ["....khhk....", "...khhhhk...", "..khhhhhhk..", "..khhhhhhk..", "..khhhhhhk.."],
    cap: ["....kkkk....", "...kCCCCk...", "..kCCCCCCk..", "..kkkkkkkk..", "..khhhhhhk.."],
  },
  e: {
    short: ["....kkkk....", "...khhhhk...", "..khhhhhhk..", "..khhhhssk..", "..khhhsssk.."],
    long: ["....kkkk....", "...khhhhk...", "..khhhhhhk..", ".khhhhhssk..", ".khhhhsssk.."],
    bun: ["..kk.kkk....", ".khhkhhhk...", ".khhhhhhhk..", "..khhhhssk..", "..khhhsssk.."],
    cap: ["....kkkk....", "...kCCCCk...", "..kCCCCCCkk.", "..kkkkkkkkkk", "..khhhsssk.."],
  },
};
const FACE = {
  s: { open: "..ksesseSk..", shut: "..ksSssSSk.." },
  n: { open: null, shut: null },
  e: { open: "..khhsssek..", shut: "..khhsssSk.." },
};
const NECK = {
  s: ["..kssssssk..", "...kSSSSk..."],
  n: ["..khhhhhhk..", "...kSSSSk..."],
  e: ["...khsssk...", "....kSSk...."],
};
const TORSO = {
  s: ["..kttttttk..", ".kttTttTttk.", ".ktkttttktk.", ".ksktttTksk.", "..kTttttTk..", "..kppppppk.."],
  n: ["..kttttttk..", ".kttttttttk.", ".ktkttttktk.", ".kskttttksk.", "..kTttttTk..", "..kppppppk.."],
  e: ["...kttttk...", "..kttttttk..", "..kttTtttk..", "..kttTstsk..", "..kTttttk...", "...kppppk..."],
};
const TORSO_TYPE = {
  s: [
    ["..kttttttk..", ".kttTttTttk.", "kttkttttkttk", "kskkttttkksk", "..kTttttTk..", "..kppppppk.."],
    ["..kttttttk..", ".kttTttTttk.", "kttkttttkttk", "kkskttttksk.", "..kTttttTk..", "..kppppppk.."],
  ],
  n: [
    ["..kttttttk..", ".kttttttttk.", "kttkttttkttk", "kskkttttkksk", "..kTttttTk..", "..kppppppk.."],
    ["..kttttttk..", ".kttttttttk.", "kttkttttkttk", ".kskttttkksk", "..kTttttTk..", "..kppppppk.."],
  ],
  e: [
    ["...kttttk...", "..kttttttk..", "..kttTttttkk", "..kttTtttsk.", "..kTttttk...", "...kppppk..."],
    ["...kttttk...", "..kttttttk..", "..kttTtttkk.", "..kttTttttsk", "..kTttttk...", "...kppppk..."],
  ],
};
const LEGS = {
  front: {
    stand: ["..kppkkppk..", "..kppkkppk..", "..kPpkkpPk..", ".kbbbkkbbbk.", "..kkk..kkk.."],
    stepA: ["..kppkkppk..", ".kppk..kppk.", ".kPpk..kpPk.", ".kbbbk.kbbk.", "..kkk...kk.."],
    stepB: ["..kppkkppk..", ".kppk..kppk.", ".kpPk..kPpk.", ".kbbk.kbbbk.", "..kk...kkk.."],
    sit: ["..kppppppk..", ".kpppppppPk.", ".kbbk..kbbk.", "............", "............"],
  },
  side: {
    stand: ["...kpppk....", "...kpppk....", "...kpPpk....", "...kbbbbk...", "...kkkkk...."],
    stepA: ["..kppkppk...", ".kppk.kppk..", ".kPk...kPk..", "kbbk...kbbk.", ".kk.....kk.."],
    stepB: ["...kppppk...", "...kppPpk...", "...kpkkPk...", "...kbkkbbk..", "...kk..kk..."],
    sit: ["...kpppppk..", "...kppppppk.", "...kbk..kbk.", "............", "............"],
  },
};

function lookColors(seed, shirt) {
  const look = lookFor(seed);
  return {
    look,
    map: {
      k: INK, h: HAIR[look.hair], s: SKIN[look.skin], S: SKIN_SHADE[look.skin], e: INK,
      t: shirt, T: shade(shirt, 0.78), C: shade(shirt, 0.78),
      p: "#3c4266", P: "#2b2f4d", b: "#26283f",
    },
  };
}

function compile(rows, map, mirror) {
  const w = rows[0].length;
  const r = new Raster(w, rows.length);
  rows.forEach((row, y) => {
    for (let x = 0; x < w; x++) {
      const ch = row[x];
      if (ch === "." || ch === " ") continue;
      r.set(mirror ? w - 1 - x : x, y, map[ch] || INK);
    }
  });
  return r.sprite(Math.floor(w / 2), rows.length - 1);
}

function bodyRows(view, style, { blink = false, legs = "stand", torso = null, bob = 0 }) {
  const head = HEAD[view][style] || HEAD[view].short;
  const faces = FACE[view];
  const face = faces.open ? (blink ? faces.shut : faces.open) : head[4];
  const upper = [...head, face, ...NECK[view], ...(torso || TORSO[view])];
  const legSet = LEGS[view === "e" ? "side" : "front"][legs];
  // bob: the upper body drops one pixel (pad on top, overlap the first leg row)
  if (bob) return ["............", ...upper, ...legSet.slice(1)];
  return [...upper, ...legSet];
}

/** All frames of one character: {stand, walk, sit, type} x {n, s, e, w}. s faces the
 *  viewer, n faces away, e is the right profile and w its mirror image. */
export function characterFrames(seed, shirt) {
  return cached(`char:${seed}:${shirt}`, () => {
    const { look, map } = lookColors(seed, shirt);
    const out = { stand: {}, walk: {}, sit: {}, type: {} };
    for (const [dir, view, mirror] of [["s", "s", false], ["n", "n", false], ["e", "e", false], ["w", "e", true]]) {
      const mk = (opts) => compile(bodyRows(view, look.style, opts), map, mirror);
      out.stand[dir] = [mk({}), mk({ blink: true })];
      out.walk[dir] = [mk({ legs: "stepA" }), mk({ bob: 1 }), mk({ legs: "stepB" }), mk({ bob: 1 })];
      out.sit[dir] = [mk({ legs: "sit" })];
      out.type[dir] = [mk({ legs: "sit", torso: TORSO_TYPE[view][0] }), mk({ legs: "sit", torso: TORSO_TYPE[view][1] })];
    }
    return out;
  });
}

// ------------------------------------------------------------------ status icons

const ICONS = {
  working: { rows: [".......", ".g.g.g.", ".......", "kkkkkkk", "kwwwwwk", "kkkkkkk"], map: { g: "#5be38d", w: "#d4d8ea" } },
  blocked: { rows: ["..kkk..", ".kyyyk.", "kyykyyk", "kyykyyk", "kyyyyyk", "kyykyyk", "kkkkkkk"], map: { y: "#ffd84a" } },
  meeting: { rows: ["kkkkkkk", "kwwwwwk", "kwkwkwk", "kwwwwwk", "kkkwkkk", "..kk..."], map: { w: "#f6f1e4" } },
  idle: { rows: ["kkkk...", "...k...", "..k....", ".k.kkk.", "kkkk.k.", "....k..", "...kkk."], map: {} },
  memo: { rows: ["kkkkkkkk", "kwkwwkwk", "kwwkkwwk", "kwwwwwwk", "kkkkkkkk"], map: { w: "#f6f1e4" } },
  pass: { rows: [".......k", "......kg", "k....kg.", "gk..kg..", ".gkkg...", "..gg...."], map: { g: "#2f9a5a", k: "#2f9a5a" } },
  fail: { rows: ["rr...rr", ".rr.rr.", "..rrr..", ".rr.rr.", "rr...rr"], map: { r: "#d7303a" } },
  alarm: { rows: ["..rrr..", ".rRRRr.", ".rRRRr.", "rrrrrrr", "kkkkkkk"], map: { r: "#d7303a", R: "#ff7a7a" } },
};

export function iconSprite(kind) {
  return cached(`icon:${kind}`, () => {
    const ic = ICONS[kind];
    if (!ic) throw new Error(`unknown icon ${kind}`);
    const sp = compile(ic.rows, { k: INK, ...ic.map }, false);
    return { ...sp, ox: Math.floor(sp.w / 2), oy: sp.h - 1 };
  });
}
