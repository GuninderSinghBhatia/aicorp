// Living office art, drawn in code (no image files). Pure: every function returns Sprite
// data; iso/scene.js turns it into canvases once and caches them.
//
// The view is 2:1 isometric (iso/geom.js): floor cells are 32x16 diamonds, furniture is
// built from boxes showing a top and two front faces, walls stand on the two back edges.
// Characters are drawn in two views, front-left ("s") and back-left ("w"); "e" and "n"
// are their mirror images, so all four grid facings read correctly on screen.
//
// Sprite = {w, h, ox, oy, px: Uint8Array, palette: string[]}: px[y*w+x] indexes palette,
// 0 is transparent, (ox, oy) is the anchor: the ground point the sprite stands on (for
// furniture and tiles, the centre of the footprint; for walls, see wallSprite).

import { HAIR, SKIN, SKIN_SHADE, lookFor } from "../sprites.js";

export const WALL_H = 44;
export const FURNITURE_KINDS = [
  "desk", "ceo_desk", "chair", "meeting_table", "sofa", "coffee_table", "coffee", "vending",
  "cooler", "plant", "rack", "kanban", "memo_board", "shelf", "aquarium",
  "lamp", "fridge", "arcade", "beanbag", "printer", "filing", "bin",
];
export const WALL_KINDS = ["plain", "window", "door", "clock", "picture", "screen", "tv"];
export const ICON_KINDS = [
  "working", "blocked", "meeting", "idle", "memo", "pass", "fail", "alarm", "coffee", "chat", "zzz", "heart",
];

const INK = "#3a2a2a";
const HW = 16; // half a tile's width
const HH = 8; // half a tile's height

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

  get(x, y) {
    return x < 0 || y < 0 || x >= this.w || y >= this.h ? 0 : this.px[y * this.w + x];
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

export function shade(hex, f) {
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

// ------------------------------------------------------------------ sketch

/** Isometric projection of a point u (along x), v (along y) cells from the anchor, z px up. */
const P = (u, v, z = 0) => [(u - v) * HW, (u + v) * HH - z];

function inside(pts, x, y) {
  let hit = false;
  for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
    const [xi, yi] = pts[i];
    const [xj, yj] = pts[j];
    if ((yi > y) !== (yj > y) && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) hit = !hit;
  }
  return hit;
}

/** Drawing ops in anchor-relative pixels; rasterised to a sprite sized to fit them. */
class Sketch {
  constructor() {
    this.ops = [];
    this.x0 = Infinity;
    this.y0 = Infinity;
    this.x1 = -Infinity;
    this.y1 = -Infinity;
  }

  _grow(x, y) {
    this.x0 = Math.min(this.x0, Math.floor(x));
    this.y0 = Math.min(this.y0, Math.floor(y));
    this.x1 = Math.max(this.x1, Math.ceil(x));
    this.y1 = Math.max(this.y1, Math.ceil(y));
  }

  poly(pts, color) {
    for (const [x, y] of pts) this._grow(x, y);
    this.ops.push(["poly", pts, color]);
    return this;
  }

  rect(x, y, w, h, color) {
    return this.poly([[x, y], [x + w, y], [x + w, y + h], [x, y + h]], color);
  }

  px(x, y, color) {
    return this.rect(x, y, 1, 1, color);
  }

  ellipse(cx, cy, rx, ry, color) {
    this._grow(cx - rx, cy - ry);
    this._grow(cx + rx, cy + ry);
    this.ops.push(["ellipse", [cx, cy, rx, ry], color]);
    return this;
  }

  /** An isometric box: footprint a x b cells centred at (u, v), standing z px up, h px tall.
   *  c = {top, left, right} colours (left: the face towards +y, right: towards +x). */
  box({ u = 0, v = 0, a, b, z = 0, h }, c) {
    const L = P(u - a / 2, v + b / 2, z);
    const F = P(u + a / 2, v + b / 2, z);
    const R = P(u + a / 2, v - b / 2, z);
    const B = P(u - a / 2, v - b / 2, z);
    const up = ([x, y]) => [x, y - h];
    if (h > 0) {
      this.poly([L, F, up(F), up(L)], c.left);
      this.poly([F, R, up(R), up(F)], c.right);
    }
    this.poly([up(B), up(R), up(F), up(L)], c.top);
    return this;
  }

  /** A quad on the face of constant v (facing +y, front-left), u from u0 to u1, z0..z1 up. */
  faceV(v, u0, u1, z0, z1, color) {
    return this.poly([P(u0, v, z0), P(u1, v, z0), P(u1, v, z1), P(u0, v, z1)], color);
  }

  /** A quad on the face of constant u (facing +x, front-right), v from v0 to v1. */
  faceU(u, v0, v1, z0, z1, color) {
    return this.poly([P(u, v0, z0), P(u, v1, z0), P(u, v1, z1), P(u, v0, z1)], color);
  }

  /** A diamond on the plane z, footprint a x b at (u, v). */
  flat(u, v, a, b, z, color) {
    return this.poly([P(u - a / 2, v - b / 2, z), P(u + a / 2, v - b / 2, z), P(u + a / 2, v + b / 2, z), P(u - a / 2, v + b / 2, z)], color);
  }

  sprite({ outline = INK } = {}) {
    const pad = outline ? 1 : 0;
    const ox = -this.x0 + pad;
    const oy = -this.y0 + pad;
    const r = new Raster(this.x1 - this.x0 + 2 * pad, this.y1 - this.y0 + 2 * pad);
    for (const [kind, g, color] of this.ops) {
      if (kind === "poly") {
        const pts = g.map(([x, y]) => [x + ox, y + oy]);
        const xs = pts.map((p) => p[0]);
        const ys = pts.map((p) => p[1]);
        for (let y = Math.floor(Math.min(...ys)); y < Math.ceil(Math.max(...ys)); y++) {
          for (let x = Math.floor(Math.min(...xs)); x < Math.ceil(Math.max(...xs)); x++) {
            if (inside(pts, x + 0.5, y + 0.5)) r.set(x, y, color);
          }
        }
      } else {
        const [cx, cy, rx, ry] = g;
        for (let y = Math.floor(cy - ry); y <= Math.ceil(cy + ry); y++) {
          for (let x = Math.floor(cx - rx); x <= Math.ceil(cx + rx); x++) {
            const dx = (x + 0.5 - cx) / rx;
            const dy = (y + 0.5 - cy) / ry;
            if (dx * dx + dy * dy <= 1) r.set(x + ox, y + oy, color);
          }
        }
      }
    }
    if (outline) r.outline(outline);
    return r.sprite(ox, oy);
  }
}

/** Box colours from one base: lit top, mid left face, dark right face. */
const tone = (base, top) => ({ top: top || shade(base, 1.12), left: base, right: shade(base, 0.78) });

// ------------------------------------------------------------------ tiles and walls

const TILE_COLORS = {
  floor: ["#e6d3ad", "#dfcca4"], // team areas: light oak
  wood: ["#c98f55", "#c2884f"], // honey boards
  carpet: ["#9a6a4c", "#946548"], // warm brown carpet
  tile: ["#cfd6d8", "#c5cdd0"], // grey-blue tiles
};

/** One floor cell: a 32x16 diamond anchored at its centre. variant 0/1 alternates. */
export function tileSprite(kind, variant = 0) {
  return cached(`tile:${kind}:${variant & 1}`, () => {
    const cols = TILE_COLORS[kind] || TILE_COLORS.floor;
    const base = cols[variant & 1];
    const s = new Sketch();
    s.flat(0, 0, 1, 1, 0, base);
    const line = shade(base, 0.9);
    if (kind === "wood" || kind === "floor") {
      // boards run along x: two seams across the cell, offset per variant
      for (const v of [-0.17, 0.17]) s.poly([P(-0.5, v), P(0.5, v), P(0.5, v + 0.03), P(-0.5, v + 0.03)], line);
      const u = variant & 1 ? -0.2 : 0.25;
      s.poly([P(u, -0.17), P(u + 0.04, -0.17), P(u + 0.04, 0.17), P(u, 0.17)], line);
    } else if (kind === "carpet") {
      s.px(-4, -1, shade(base, 1.1)).px(6, 2, shade(base, 1.1)).px(-1, 3, shade(base, 0.92));
    } else if (kind === "tile") {
      s.poly([P(-0.5, -0.02), P(0.5, -0.02), P(0.5, 0.02), P(-0.5, 0.02)], line);
      s.poly([P(-0.02, -0.5), P(0.02, -0.5), P(0.02, 0.5), P(-0.02, 0.5)], line);
    }
    // a soft seam on the cell's two front edges
    s.poly([P(-0.5, 0.5), P(0.5, 0.5), P(0.5, 0.46), P(-0.5, 0.46)], shade(base, 0.94));
    s.poly([P(0.5, -0.5), P(0.5, 0.5), P(0.46, 0.5), P(0.46, -0.5)], shade(base, 0.94));
    return s.sprite({ outline: null });
  });
}

const SLAB = "#b5654a";
const SLAB_DARK = "#8e4a37";

/** The floor slab's edge under a front cell: "x" under the edge facing +x (front-right),
 *  "y" under the edge facing +y (front-left). Anchored like the cell's tile. */
export function edgeSprite(side) {
  return cached(`edge:${side}`, () => {
    const s = new Sketch();
    const d = 10;
    if (side === "x") {
      s.poly([P(0.5, -0.5), P(0.5, 0.5), P(0.5, 0.5, -d), P(0.5, -0.5, -d)], SLAB_DARK);
      s.poly([P(0.5, -0.5, -4), P(0.5, 0.5, -4), P(0.5, 0.5, -5), P(0.5, -0.5, -5)], shade(SLAB_DARK, 0.85));
    } else {
      s.poly([P(-0.5, 0.5), P(0.5, 0.5), P(0.5, 0.5, -d), P(-0.5, 0.5, -d)], SLAB);
      s.poly([P(-0.5, 0.5, -4), P(0.5, 0.5, -4), P(0.5, 0.5, -5), P(-0.5, 0.5, -5)], shade(SLAB, 0.85));
    }
    return s.sprite({ outline: null });
  });
}

const WALL = "#f1e6cf";
const WALL_SIDE = "#e2d3b4";
const TRIM = "#8a5a3c";
const GLASS = "#9fd3ea";
const GLASS_HI = "#d7f0fa";

/** One cell of wall, standing on a back edge, anchored at the floor cell's centre.
 *  side "back": on the cell's -y edge (wall faces +y); "left": on its -x edge (faces +x).
 *  kind: plain | window | door | clock | picture | screen | tv. light (iso/ambience.js
 *  lightFor) tints the window panes and switches the TV on after dark. */
export function wallSprite(side, kind = "plain", light = null) {
  const glass = (light && light.glass) || GLASS;
  const glassHi = (light && light.glassHi) || GLASS_HI;
  const on = !!(light && light.lamps);
  return cached(`wall:${side}:${kind}:${glass}:${on}`, () => {
    const s = new Sketch();
    const t = 4; // wall thickness in px of rise along the cap
    // q(a, z): a point along the edge (a from -0.5 to 0.5) at height z
    const q = side === "back" ? (a, z) => P(a, -0.5, z) : (a, z) => P(-0.5, a, z);
    const face = (a0, a1, z0, z1, color) => s.poly([q(a0, z0), q(a1, z0), q(a1, z1), q(a0, z1)], color);
    face(-0.5, 0.5, 0, WALL_H, side === "back" ? WALL : WALL_SIDE);
    face(-0.5, 0.5, 0, 4, TRIM); // skirting board
    face(-0.5, 0.5, WALL_H - 2, WALL_H, shade(side === "back" ? WALL : WALL_SIDE, 0.9));
    // the cap: the wall's top, seen from above
    const back = side === "back" ? (a) => P(a, -0.5 - t / HH / 2, WALL_H) : (a) => P(-0.5 - t / HH / 2, a, WALL_H);
    s.poly([q(-0.5, WALL_H), q(0.5, WALL_H), back(0.5), back(-0.5)], "#6e4a3a");
    if (kind === "window") {
      face(-0.36, 0.36, 14, 38, TRIM);
      face(-0.3, 0.3, 16, 36, glass);
      face(-0.3, 0.0, 26, 36, glassHi);
      face(-0.02, 0.02, 16, 36, TRIM);
      face(-0.36, 0.36, 13, 15, shade(TRIM, 1.2)); // sill
    } else if (kind === "door") {
      face(-0.34, 0.34, 0, 34, shade(TRIM, 0.8));
      face(-0.28, 0.28, 0, 31, "#a9744d");
      face(-0.22, 0.22, 18, 28, "#c08a5e");
      face(0.16, 0.2, 14, 17, "#f2c94c"); // handle
    } else if (kind === "clock") {
      face(-0.12, 0.12, 26, 36, INK);
      face(-0.1, 0.1, 27, 35, "#fffaf0");
      face(-0.01, 0.01, 30, 34, INK);
      face(0.0, 0.07, 30, 31, INK);
    } else if (kind === "picture") {
      face(-0.25, 0.25, 18, 34, TRIM);
      face(-0.21, 0.21, 20, 32, "#9cc7a4");
      face(-0.21, 0.21, 20, 25, "#6f9e6a");
      face(0.05, 0.13, 27, 31, "#f2c94c");
    } else if (kind === "screen") {
      // a presentation screen: a pale sheet on a dark frame, a bar chart on it
      face(-0.46, 0.46, 12, 38, "#3e404c");
      face(-0.42, 0.42, 14, 36, "#fbfbf7");
      face(-0.3, -0.18, 17, 23, "#7fb6e8");
      face(-0.12, 0.0, 17, 28, "#7be3a0");
      face(0.06, 0.18, 17, 32, "#f2c94c");
      face(0.24, 0.36, 17, 25, "#ff9a8a");
    } else if (kind === "tv") {
      face(-0.4, 0.4, 16, 34, "#23242e");
      face(-0.35, 0.35, 18, 32, on ? "#8fd0ff" : "#3a4a66");
      face(-0.35, 0.35, 18, 22, on ? "#6fbf6a" : "#33473f"); // a field: a match is on
      face(-0.05, 0.02, 24, 26, "#ffffff");
      face(-0.06, 0.06, 13, 16, "#23242e"); // bracket
    }
    return s.sprite({ outline: null });
  });
}

// ------------------------------------------------------------------ furniture

const SCREEN = {
  working: "#7be3a0", idle: "#7fb6e8", blocked: "#ff7a7a", off: "#3d3b50", meeting: "#7fb6e8",
};
const WOOD = "#b07a4c";
const DARK_WOOD = "#6e4326";
const METAL = "#a7adb8";
const CHAIR = "#4a4b5c";

/** A CRT monitor at (u, v) on a surface z px up, its screen on the face towards +y. */
function monitor(s, u, v, z, screen) {
  s.box({ u, v: v - 0.05, a: 0.22, b: 0.2, z, h: 2 }, tone("#3e404c"));
  s.box({ u, v: v - 0.14, a: 0.52, b: 0.4, z: z + 2, h: 15 }, tone("#5a5d6b", "#6c7080"));
  const fv = v - 0.14 + 0.2;
  s.faceV(fv, u - 0.22, u + 0.22, z + 4, z + 15, "#2c2e38");
  s.faceV(fv, u - 0.18, u + 0.18, z + 5, z + 14, SCREEN[screen] || SCREEN.idle);
  if (screen !== "off") s.faceV(fv, u - 0.15, u - 0.02, z + 12, z + 13, "#ffffff");
  if (screen === "working") {
    s.faceV(fv, u - 0.15, u + 0.08, z + 9, z + 10, "#e9fff0");
    s.faceV(fv, u - 0.15, u + 0.0, z + 7, z + 8, "#e9fff0");
  }
}

function furniture(kind, opts) {
  const s = new Sketch();
  const fw = opts.w || 1;
  const fd = opts.h || 1;
  switch (kind) {
    case "desk": {
      // side panels as legs, a drawer pedestal, then the desktop on top
      s.box({ u: -0.44, a: 0.07, b: 0.7, h: 9 }, tone("#9a9ca6"));
      s.box({ u: 0.3, v: -0.02, a: 0.3, b: 0.66, h: 9 }, tone("#a9abb5"));
      s.faceV(0.31, 0.18, 0.42, 5, 6, "#7d808c");
      s.box({ a: 0.98, b: 0.78, z: 9, h: 2 }, tone("#b8bac4", "#d6d8df"));
      monitor(s, -0.08, -0.06, 11, opts.screen);
      s.box({ u: -0.04, v: 0.25, a: 0.46, b: 0.14, z: 11, h: 1 }, tone("#e8e4da")); // keyboard
      s.box({ u: 0.36, v: -0.22, a: 0.13, b: 0.13, z: 11, h: 3 }, tone("#f6f1e4")); // mug
      break;
    }
    case "ceo_desk": {
      s.box({ a: fw - 0.1, b: 0.8, h: 12 }, tone(DARK_WOOD, "#8a5a36"));
      s.faceV(0.4, -fw / 2 + 0.15, fw / 2 - 0.15, 2, 10, shade(DARK_WOOD, 0.85));
      monitor(s, 0.35, -0.08, 12, opts.screen);
      s.box({ u: -0.45, v: 0.0, a: 0.4, b: 0.3, z: 12, h: 1 }, tone("#fbf6ea")); // papers
      s.box({ u: -0.1, v: 0.22, a: 0.3, b: 0.08, z: 12, h: 3 }, tone("#d9b44a")); // nameplate
      break;
    }
    case "chair": {
      s.box({ a: 0.12, b: 0.12, h: 6 }, tone("#2e2f3a"));
      s.box({ a: 0.42, b: 0.42, z: 6, h: 3 }, tone(CHAIR, "#5d5f73"));
      break;
    }
    case "meeting_table": {
      s.box({ a: fw - 0.25, b: fd - 0.25, h: 11 }, tone(WOOD, "#c99a68"));
      s.flat(0, 0, fw - 0.9, fd - 0.9, 11, "#5f9a52"); // green inlay
      s.box({ u: -0.6, v: 0.1, a: 0.35, b: 0.25, z: 11, h: 1 }, tone("#fbf6ea"));
      s.box({ u: 0.7, v: -0.2, a: 0.14, b: 0.14, z: 11, h: 3 }, tone("#f6f1e4"));
      break;
    }
    case "sofa": {
      const c = "#c0573f";
      s.box({ a: fw - 0.2, b: 0.75, h: 7 }, tone(c));
      s.box({ v: -0.28, a: fw - 0.2, b: 0.2, z: 7, h: 9 }, tone(shade(c, 0.92)));
      s.box({ u: -fw / 2 + 0.2, v: 0.08, a: 0.2, b: 0.55, z: 7, h: 4 }, tone(shade(c, 0.95)));
      s.box({ u: fw / 2 - 0.2, v: 0.08, a: 0.2, b: 0.55, z: 7, h: 4 }, tone(shade(c, 0.95)));
      s.box({ u: -0.3, v: 0.05, a: 0.4, b: 0.4, z: 7, h: 2 }, tone("#f0c36b")); // cushion
      break;
    }
    case "coffee_table": {
      s.box({ a: 0.7, b: 0.7, h: 6 }, tone("#d6dde2", "#e9f3f7"));
      s.flat(0, 0, 0.5, 0.5, 6, "#bfe3f0");
      s.box({ u: 0.1, v: -0.1, a: 0.16, b: 0.16, z: 6, h: 3 }, tone("#f6f1e4"));
      break;
    }
    case "coffee": {
      s.box({ a: 0.85, b: 0.7, h: 12 }, tone(WOOD, "#c99a68"));
      s.box({ u: -0.08, v: -0.08, a: 0.42, b: 0.36, z: 12, h: 14 }, tone("#5b5f6b"));
      s.faceV(0.1, -0.22, 0.06, 15, 22, "#2c2e36");
      s.faceV(0.1, -0.16, -0.04, 13, 15, "#f6f1e4"); // cup
      s.faceV(0.1, 0.01, 0.06, 23, 25, "#e0453f"); // light
      break;
    }
    case "vending": {
      const red = "#d24a3e";
      s.box({ a: 0.82, b: 0.7, h: 34 }, tone(red));
      s.faceV(0.35, -0.34, 0.16, 12, 31, "#2b2e3a");
      const goods = ["#f2c94c", "#7fd38a", "#7fb6e8", "#ff9a8a", "#f6f1e4", "#c58be0"];
      for (let row = 0; row < 3; row++) {
        for (let col = 0; col < 3; col++) {
          const u0 = -0.3 + col * 0.15;
          const z0 = 14 + row * 6;
          s.faceV(0.35, u0, u0 + 0.09, z0, z0 + 4, goods[(row * 3 + col) % goods.length]);
        }
      }
      s.faceV(0.35, 0.2, 0.32, 22, 28, "#f6f1e4"); // buttons panel
      s.faceV(0.35, -0.3, 0.1, 4, 8, "#1d1b26"); // slot
      break;
    }
    case "cooler": {
      s.box({ a: 0.5, b: 0.5, h: 16 }, tone("#e9e6df"));
      s.faceV(0.25, -0.1, 0.0, 9, 11, "#4a7fd4");
      s.box({ a: 0.36, b: 0.36, z: 16, h: 11 }, tone("#8cc8ef", "#b9e2f8"));
      break;
    }
    case "plant": {
      s.box({ a: 0.42, b: 0.42, h: 8 }, tone("#c87a4a", "#7a4a2c"));
      const g = "#3f8f43";
      const lg = "#6cc25a";
      s.ellipse(0, -14, 7, 5, g).ellipse(-4, -18, 5, 4, g).ellipse(4, -19, 5, 4, g).ellipse(0, -23, 4, 4, g);
      s.ellipse(-2, -19, 2, 2, lg).ellipse(3, -15, 2, 1.5, lg).ellipse(1, -24, 1.5, 1.5, lg);
      break;
    }
    case "rack": {
      s.box({ a: 0.75, b: 0.7, h: 34 }, tone("#3d3f4f", "#55586b"));
      const on = Math.max(0, Math.min(4, opts.on | 0));
      for (let i = 0; i < 4; i++) {
        const z0 = 6 + i * 7;
        s.faceV(0.35, -0.3, 0.3, z0, z0 + 5, "#22232d");
        const lit = i < on ? "#5be38d" : "#4a4c5c";
        s.faceV(0.35, -0.24, -0.18, z0 + 2, z0 + 3, lit);
        s.faceV(0.35, -0.12, -0.06, z0 + 2, z0 + 3, i < on ? "#f2c94c" : "#4a4c5c");
      }
      break;
    }
    case "kanban":
    case "memo_board": {
      const memo = kind === "memo_board";
      const half = fw / 2 - 0.1;
      // two legs and a board standing just in front of the back wall
      s.box({ u: -half + 0.08, v: -0.25, a: 0.06, b: 0.06, h: 10 }, tone(METAL));
      s.box({ u: half - 0.08, v: -0.25, a: 0.06, b: 0.06, h: 10 }, tone(METAL));
      s.box({ v: -0.25, a: fw - 0.15, b: 0.08, z: 8, h: 24 }, tone(memo ? "#8a5a3c" : "#b9bec8"));
      s.faceV(-0.21, -half + 0.05, half - 0.05, 10, 30, memo ? "#c4935f" : "#fbfbf7");
      const notes = memo ? ["#f2c94c", "#fbf6ea", "#9db8ff", "#f2c94c", "#fbf6ea"]
        : ["#f2c94c", "#9db8ff", "#7be3a0", "#f2c94c", "#ff9a8a", "#9db8ff"];
      const count = Math.min(notes.length, Math.max(0, opts.count ?? notes.length));
      for (let i = 0; i < count; i++) {
        const u0 = -half + 0.15 + (i % 3) * ((fw - 0.5) / 3);
        const z0 = 22 - Math.floor(i / 3) * 9;
        s.faceV(-0.21, u0, u0 + 0.22, z0, z0 + 6, notes[i]);
      }
      if (!memo) {
        for (const k of [1, 2]) {
          const u0 = -half + 0.05 + k * ((fw - 0.3) / 3);
          s.faceV(-0.21, u0, u0 + 0.02, 11, 29, "#d0d4dc");
        }
        s.faceV(-0.21, -half + 0.05, half - 0.05, 8, 10, "#9aa0ab"); // marker tray
      }
      break;
    }
    case "shelf": {
      s.box({ v: -0.2, a: fw - 0.1, b: 0.45, h: 28 }, tone(WOOD, "#c99a68"));
      const spines = ["#d24a3e", "#4a7fd4", "#f2c94c", "#5f9a52", "#f6f1e4", "#8a5ac0", "#4a7fd4", "#d24a3e"];
      for (const z0 of [3, 12, 21]) {
        s.faceV(0.025, -fw / 2 + 0.1, fw / 2 - 0.1, z0 - 1, z0, shade(WOOD, 0.7));
        const n = Math.floor((fw - 0.3) / 0.11);
        for (let i = 0; i < n; i++) {
          if ((i + z0) % 5 === 0) continue;
          const u0 = -fw / 2 + 0.15 + i * 0.11;
          s.faceV(0.025, u0, u0 + 0.08, z0, z0 + 6 + ((i * 7 + z0) % 2), spines[(i + z0) % spines.length]);
        }
      }
      break;
    }
    case "aquarium": {
      s.box({ a: 0.85, b: 0.6, h: 9 }, tone(DARK_WOOD, "#8a5a36"));
      s.box({ a: 0.8, b: 0.55, z: 9, h: 13 }, { top: "#d7f0fa", left: "#7cc6e6", right: "#5fa9cc" });
      s.faceV(0.275, -0.3, 0.3, 10, 12, "#e4d39a"); // sand
      s.faceV(0.275, -0.15, -0.02, 15, 17, "#f28c3a"); // fish
      s.faceV(0.275, 0.1, 0.2, 18, 19, "#f2c94c");
      s.faceV(0.275, 0.24, 0.27, 11, 19, "#3f8f43"); // weed
      break;
    }
    case "lamp": {
      // a floor lamp: round base, thin pole, drum shade (glows when opts.lit)
      s.box({ a: 0.34, b: 0.34, h: 2 }, tone("#5a4a3e"));
      s.box({ a: 0.06, b: 0.06, z: 2, h: 26 }, tone("#8a7a6a"));
      const shadeC = opts.lit ? "#ffe9a8" : "#f1dfb8";
      s.box({ a: 0.42, b: 0.42, z: 26, h: 10 }, { top: opts.lit ? "#fff6d0" : "#e8d5ad", left: shadeC, right: shade(shadeC, 0.86) });
      break;
    }
    case "fridge": {
      s.box({ a: 0.78, b: 0.7, h: 36 }, tone("#e9eef2", "#f7fafc"));
      s.faceV(0.35, -0.38, 0.38, 24, 25, "#b8c2cc"); // freezer split
      s.faceV(0.35, 0.22, 0.27, 27, 33, "#9aa6b2"); // handles
      s.faceV(0.35, 0.22, 0.27, 12, 21, "#9aa6b2");
      s.faceV(0.35, -0.25, -0.1, 16, 20, "#f2c94c"); // a note under a magnet
      s.faceV(0.35, -0.05, 0.05, 28, 31, "#ff9a8a");
      break;
    }
    case "arcade": {
      const body = "#4a3aa0";
      s.box({ a: 0.8, b: 0.72, h: 36 }, tone(body));
      s.faceV(0.36, -0.3, 0.3, 22, 32, "#1d1b26");
      s.faceV(0.36, -0.25, 0.25, 23, 31, opts.lit ? "#7be3a0" : "#3f8f63");
      s.faceV(0.36, -0.15, -0.05, 26, 28, "#ffd84a"); // something on screen
      s.faceV(0.36, 0.06, 0.12, 25, 27, "#ff7a7a");
      s.box({ v: 0.32, a: 0.72, b: 0.2, z: 16, h: 3 }, tone("#2b2e3a")); // control deck
      s.box({ u: -0.15, v: 0.33, a: 0.06, b: 0.06, z: 19, h: 3 }, tone("#e0453f")); // stick
      s.box({ u: 0.12, v: 0.33, a: 0.07, b: 0.07, z: 19, h: 1 }, tone("#f2c94c"));
      s.box({ u: 0.24, v: 0.33, a: 0.07, b: 0.07, z: 19, h: 1 }, tone("#7fb6e8"));
      s.faceV(0.36, -0.3, 0.3, 33, 36, "#f2c94c"); // marquee
      break;
    }
    case "beanbag": {
      const c = opts.color || "#5f9a52";
      s.ellipse(0, -3, 10, 6, shade(c, 0.8)).ellipse(0, -5, 9, 5, c).ellipse(-2, -8, 6, 4, shade(c, 1.12));
      break;
    }
    case "printer": {
      s.box({ a: 0.8, b: 0.6, h: 10 }, tone("#c9ccd4"));
      s.box({ a: 0.7, b: 0.55, z: 10, h: 8 }, tone("#e7e9ee", "#f4f5f8"));
      s.box({ u: -0.05, v: 0.05, a: 0.4, b: 0.35, z: 18, h: 1 }, tone("#fbf6ea")); // paper
      s.faceV(0.3, 0.18, 0.3, 13, 15, "#5be38d"); // ready light
      s.faceV(0.3, -0.3, 0.1, 5, 7, "#8d919c"); // tray
      break;
    }
    case "filing": {
      s.box({ a: 0.55, b: 0.6, h: 24 }, tone("#8d97a8", "#a5afbf"));
      for (const z0 of [3, 11, 19]) {
        s.faceV(0.3, -0.22, 0.22, z0, z0 + 6, "#9ea8b8");
        s.faceV(0.3, -0.07, 0.07, z0 + 4, z0 + 5, "#5a6170");
      }
      break;
    }
    case "bin": {
      s.box({ a: 0.3, b: 0.3, h: 7 }, tone("#6d7484"));
      s.flat(0, 0, 0.22, 0.22, 7, "#3c4150");
      s.box({ u: 0.02, v: -0.03, a: 0.1, b: 0.1, z: 6, h: 2 }, tone("#fbf6ea")); // crumpled paper
      break;
    }
    default:
      throw new Error(`unknown furniture kind ${kind}`);
  }
  return s.sprite();
}

/** A piece of furniture anchored at its footprint's centre on the ground. opts: w, h (the
 *  footprint in cells), desk/ceo_desk {screen}, rack {on}, boards {count}, lamp/arcade
 *  {lit}, beanbag {color}. */
export function furnitureSprite(kind, opts = {}) {
  return cached(`furn:${kind}:${JSON.stringify(opts)}`, () => furniture(kind, opts));
}

/** A rug lying flat on the floor, footprint w x h cells, anchored at its centre. Rugs do
 *  not block; they are drawn with the floor, under everything standing on them. */
export function rugSprite(w, h, color, round = false) {
  return cached(`rug:${w}:${h}:${color}:${round}`, () => {
    const s = new Sketch();
    const edge = shade(color, 0.8);
    if (round) {
      const rx = ((w + h) / 2) * HW * 0.82;
      const ry = rx / 2;
      s.ellipse(0, 0, rx, ry, edge).ellipse(0, 0, rx - 2, ry - 1, color).ellipse(0, 0, rx * 0.55, ry * 0.55, shade(color, 1.1));
    } else {
      s.flat(0, 0, w - 0.15, h - 0.15, 0, edge);
      s.flat(0, 0, w - 0.35, h - 0.35, 0, color);
      s.flat(0, 0, w - 0.75, h - 0.75, 0, shade(color, 1.08));
    }
    return s.sprite({ outline: null });
  });
}

/** A soft pool of lamp light on the floor (drawn with the floor, at dusk and night). */
export function glowSprite(radiusCells = 1.6) {
  return cached(`glow:${radiusCells}`, () => {
    const s = new Sketch();
    const rx = radiusCells * HW;
    s.ellipse(0, 0, rx, rx / 2, "#f7d98a").ellipse(0, 0, rx * 0.6, rx * 0.3, "#fbe7ad");
    return s.sprite({ outline: null });
  });
}

// ------------------------------------------------------------------ characters

// Keys: k ink, h hair, s skin, S skin shade, e eye, r blush, t shirt, T shirt shade,
// p trousers, b shoes, C cap. 14 x 24, feet on the last row. View "s" is the front
// three-quarter view facing left; "w" the back three-quarter view facing left.
const W = 14;
const HEADS = {
  s: {
    short: ["....kkkkkk....", "...khhhhhhkk..", "..khhhhhhhhhk.", ".khhhhhhhhhhk.", ".khhhhhhhhhhhk", ".khhshhhhhhhhk", ".kssssshshhhhk", ".ksssssssshhk."],
    long: ["....kkkkkk....", "...khhhhhhkk..", "..khhhhhhhhhk.", ".khhhhhhhhhhhk", ".khhhhhhhhhhhk", ".khhshhhhhhhhk", ".kssssshshhhhk", ".ksssssssshhhk"],
    bun: ["....kkk.......", "...khhhk.kkk..", "...kkhhkkhhhk.", ".khhhhhhhhhhk.", ".khhhhhhhhhhhk", ".khhshhhhhhhhk", ".kssssshshhhhk", ".ksssssssshhk."],
    cap: ["....kkkkkk....", "...kCCCCCCk...", "..kCCCCCCCCk..", ".kCCCCCCCCCCk.", "kkkkkkkCCCCCCk", ".khhshhhhhhhhk", ".kssssshshhhhk", ".ksssssssshhk."],
  },
  w: {
    short: ["....kkkkkk....", "..kkhhhhhhk...", ".khhhhhhhhhk..", ".khhhhhhhhhhk.", "khhhhhhhhhhhk.", "khhhhhhhhhhhk.", "khhhhhhhhhhhk.", ".khhhhhhhhhhk."],
    long: ["....kkkkkk....", "..kkhhhhhhk...", ".khhhhhhhhhk..", "khhhhhhhhhhhk.", "khhhhhhhhhhhk.", "khhhhhhhhhhhk.", "khhhhhhhhhhhk.", "khhhhhhhhhhhk."],
    bun: [".......kkk....", "..kkk.khhhk...", ".khhhkkhhkk...", ".khhhhhhhhhk..", "khhhhhhhhhhhk.", "khhhhhhhhhhhk.", "khhhhhhhhhhhk.", ".khhhhhhhhhhk."],
    cap: ["....kkkkkk....", "...kCCCCCCk...", "..kCCCCCCCCk..", ".kCCCCCCCCCCk.", ".kCCCCCCCCkkkk", "khhhhhhhhhhhk.", "khhhhhhhhhhhk.", ".khhhhhhhhhhk."],
  },
};
const FACES = {
  s: {
    open: [".ksekssekshhk.", ".ksekssekshhk.", ".krssssssrshk.", "..kkssssskk..."],
    shut: [".kssssssssshk.", ".kskksskkshhk.", ".krssssssrshk.", "..kkssssskk..."],
  },
  w: {
    open: ["kshhhhhhhhhhk.", ".kshhhhhhhhk..", "..khhhhhhhhk..", "...kkhhhhkk..."],
    shut: null,
  },
};
const LONG_FACE = {
  s: [".ksekssekshhhk", ".ksekssekshhhk", ".krssssssrhhhk", "..kkssssskkhk."],
  w: ["khhhhhhhhhhhk.", "khhhhhhhhhhhk.", ".khhhhhhhhhk..", "..kkhhhhhkk..."],
};
const TORSOS = {
  s: ["....kSSSk.....", "...kttTttk....", "..kttttTttk...", ".kstkttttktk..", ".kskttttTksk..", "..kkTTTTTkk..."],
  w: [".....kSSSk....", "....kttttTk...", "...kttttttTk..", "..ktkttttktsk.", "..kskttttTksk.", "...kkTTTTTkk.."],
};
const TYPING = {
  s: [
    ["....kSSSk.....", "...kttTttk....", "..kttttTttk...", "ksskttttktk...", ".kkkttttTk....", "..kkTTTTTkk..."],
    ["....kSSSk.....", "...kttTttk....", "..kttttTttk...", ".ksstttttktk..", "kskkttttTk....", "..kkTTTTTkk..."],
  ],
  w: [
    [".....kSSSk....", "....kttttTk...", "...kttttttTk..", "kssttttttktk..", ".kkkttttTksk..", "...kkTTTTTkk.."],
    [".....kSSSk....", "....kttttTk...", "...kttttttTk..", ".ksstttttktk..", "ksskttttTksk..", "...kkTTTTTkk.."],
  ],
};
const LEGS = {
  stand: ["...kppkppk....", "...kppkppk....", "..kbbbkbbbk...", "...kkk.kkk...."],
  stepA: ["...kppkppk....", "..kppk.kppk...", ".kbbbk..kbbk..", "..kkk....kk..."],
  stepB: ["...kppkppk....", "....kpkppk....", "...kbbkbbbk...", "....kk.kkk...."],
  sit: ["..kpppppppk...", ".kbbkpppk.....", ".kkk.kbbk....."],
};

function lookColors(seed, shirt) {
  const look = lookFor(seed);
  return {
    look,
    map: {
      k: INK, h: HAIR[look.hair], s: SKIN[look.skin], S: SKIN_SHADE[look.skin], e: "#2a1d1d",
      r: "#f0a0a0", t: shirt, T: shade(shirt, 0.78), C: shade(shirt, 0.78),
      p: "#3c4266", b: "#2a2632",
    },
  };
}

function compile(rows, map, mirror) {
  const w = rows[0].length;
  const r = new Raster(w, rows.length);
  rows.forEach((row, y) => {
    for (let x = 0; x < w; x++) {
      const ch = row[x];
      if (ch === "." || ch === " " || ch === undefined) continue;
      r.set(mirror ? w - 1 - x : x, y, map[ch] || INK);
    }
  });
  return r.sprite(Math.floor(w / 2), rows.length - 1);
}

function bodyRows(view, style, { blink = false, legs = "stand", torso = null, bob = 0 }) {
  const head = HEADS[view][style] || HEADS[view].short;
  let face = FACES[view].open;
  if (style === "long") face = LONG_FACE[view];
  else if (blink && FACES[view].shut) face = FACES[view].shut;
  const upper = [...head, ...face, ...(torso || TORSOS[view])];
  const legRows = LEGS[legs].slice(0, legs === "sit" ? 3 : 4);
  if (bob) return [".".repeat(W), ...upper, ...legRows.slice(1)];
  return [...upper, ...legRows];
}

/** All frames of one character: {stand, walk, sit, type} x {n, s, e, w}. On screen: s is
 *  front-left, e front-right (mirror of s), w back-left, n back-right (mirror of w). */
export function characterFrames(seed, shirt) {
  return cached(`char:${seed}:${shirt}`, () => {
    const { look, map } = lookColors(seed, shirt);
    const out = { stand: {}, walk: {}, sit: {}, type: {} };
    for (const [dir, view, mirror] of [["s", "s", false], ["e", "s", true], ["w", "w", false], ["n", "w", true]]) {
      const mk = (opts) => compile(bodyRows(view, look.style, opts), map, mirror);
      out.stand[dir] = [mk({}), mk({ blink: true })];
      out.walk[dir] = [mk({ legs: "stepA" }), mk({ bob: 1 }), mk({ legs: "stepB" }), mk({ bob: 1 })];
      out.sit[dir] = [mk({ legs: "sit" })];
      out.type[dir] = [mk({ legs: "sit", torso: TYPING[view][0] }), mk({ legs: "sit", torso: TYPING[view][1] })];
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
  coffee: { rows: [".s.s...", "..s.s..", "kkkkk..", "kwwwkkk", "kwwwk.k", "kwwwkkk", ".kkk..."], map: { w: "#f6f1e4", s: "#c8cbd6" } },
  chat: { rows: [".kkkkkk.", "kwwwwwwk", "kwkwkwwk", "kwwwwwwk", ".kkwkkk.", "..kk...."], map: { w: "#ffffff" } },
  zzz: { rows: ["....bbb", ".....b.", "....bbb", "bbb....", ".b.....", "bbb...."], map: { b: "#6a7bd4" } },
  heart: { rows: [".rr.rr.", "rRrrrrr", "rrrrrrr", ".rrrrr.", "..rrr..", "...r..."], map: { r: "#e0453f", R: "#ff9a8a" } },
};

export function iconSprite(kind) {
  return cached(`icon:${kind}`, () => {
    const ic = ICONS[kind];
    if (!ic) throw new Error(`unknown icon ${kind}`);
    const sp = compile(ic.rows, { k: "#1d1b2f", ...ic.map }, false);
    return { ...sp, ox: Math.floor(sp.w / 2), oy: sp.h - 1 };
  });
}

// ------------------------------------------------------------------ the office cat

// Keys: k ink, o fur, O fur shade, w white, e eye, p nose. 12 x 9, feet on the last row.
// "s" is the front three-quarter view facing left, "w" the back view; e and n mirror them.
const CAT = {
  s: {
    sit: ["............", ".k.k........", "kokok.......", "kowok.......", "koeok...kk..", ".kpk.kkkook.", ".kwwkooook..", ".kwwkOoOok..", "..kk.kk.kk.."],
    walkA: ["............", "............", ".k.k........", "kokok.......", "koeokkkkkkk.", ".kpkoooooook", "..kwoOoOook.", "..kk.k..kk..", ".kk...k..kk."],
    walkB: ["............", "............", ".k.k........", "kokok.......", "koeokkkkkkk.", ".kpkoooooook", "..kwoOoOook.", "...kk.kk.k..", "...kk.kk.kk."],
    loaf: ["............", "............", "............", ".k.k........", "kokokkkkkk..", "kowkoooooook", "kkkkoOoOooko", ".kOOOOOOOkk.", "..kkkkkkkk.."],
  },
  w: {
    sit: ["............", "........k.k.", ".......kokok", ".......koook", ".kk....kook.", ".kookkkkook.", "..koooookk..", "..kOoOoOk...", "..kk.kk.kk.."],
    walkA: ["............", "............", "........k.k.", ".......kokok", ".kkkkkkkoook", "kooooooooook", ".kooOoOoook.", "..kk..k.kk..", ".kk..k..kk.."],
    walkB: ["............", "............", "........k.k.", ".......kokok", ".kkkkkkkoook", "kooooooooook", ".kooOoOoook.", "..k.kk.kk...", ".kk.kk.kk..."],
    loaf: ["............", "............", "............", "........k.k.", "..kkkkkkokok", "kooooooooook", "okooOoOoook.", ".kkOOOOOOOk.", "..kkkkkkkk.."],
  },
};

/** The cat's frames: {sit, walk, loaf} x {n, s, e, w}; walk has 2 frames, the rest 1. */
export function catFrames(fur = "#e8973f") {
  return cached(`cat:${fur}`, () => {
    const map = { k: INK, o: fur, O: shade(fur, 0.78), w: "#fbf6ea", e: "#2a1d1d", p: "#f08a8a" };
    const out = { sit: {}, walk: {}, loaf: {} };
    for (const [dir, view, mirror] of [["s", "s", false], ["e", "s", true], ["w", "w", false], ["n", "w", true]]) {
      const rows = CAT[view];
      out.sit[dir] = [compile(rows.sit, map, mirror)];
      out.walk[dir] = [compile(rows.walkA, map, mirror), compile(rows.walkB, map, mirror)];
      out.loaf[dir] = [compile(rows.loaf, map, mirror)];
    }
    return out;
  });
}
