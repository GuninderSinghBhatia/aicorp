// The living office: a cosy isometric pixel-art building (iso/geom.js) where agents walk
// between the places iso/behaviour.js says they belong. Owns the animation loop, the
// camera and click hit-testing; everything it shows comes from view(state).

import { OWNER, teamSwatch } from "../sprites.js";
import {
  WALL_H, catFrames, characterFrames, edgeSprite, furnitureSprite, glowSprite, iconSprite, rugSprite,
  tileSprite, wallSprite,
} from "./art.js";
import { lightFor } from "./ambience.js";
import { bubblesOf, errandsBetween, idleLifeIcon, placesOf } from "./behaviour.js";
import { depthOf, facingOf, toCell, toScreen } from "./geom.js";
import { buildMap, layoutKey } from "./map.js";
import { findPath } from "./path.js";

const WALK_CELLS_PER_S = 4;
const FPS = 30;
const AMBIENT_MS = 260; // redraw interval when only typing/breathing animates
const ERRAND_PAUSE_MS = 900;
const ENDED = new Set(["finished", "failed", "halted"]);
const PIXEL_FONT = '"Pixelify Sans", "Courier New", monospace';
const DIR_STEP = { e: [1, 0], w: [-1, 0], s: [0, 1], n: [0, -1] };
const CAT_CELLS_PER_S = 2.2;
const CAT_REST_S = [5, 14]; // how long the cat sits between strolls
const CAT_ROOMS = new Set(["ceo", "meeting", "break", "independent"]);
const FOLLOW_EASE = 6; // camera catch-up rate when following someone (per second)
const DEFAULT_DISPLAY = { names: true, bubbles: true, pet: true, idleLife: true };
const SLAB_D = 10; // the floor slab's visible thickness under the front edges
const SEAT_LIFT = 7; // a seated person sits this many px up, on the chair

/** Where a person standing on (fractional) cell x, y touches the ground. */
function feet(x, y) {
  return toScreen({ x, y });
}

/** The centre of a piece of furniture's footprint, on the ground. */
function furnitureCentre(f) {
  return { x: f.x + (f.w - 1) / 2, y: f.y + (f.h - 1) / 2 };
}

function furnitureAnchor(f) {
  return toScreen(furnitureCentre(f));
}

// ------------------------------------------------------------------ sprite -> canvas

const spriteCanvases = new WeakMap();

function hexRgb(hex) {
  const n = parseInt(hex.slice(1), 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

function spriteCanvas(sp) {
  let c = spriteCanvases.get(sp);
  if (c) return c;
  c = document.createElement("canvas");
  c.width = sp.w;
  c.height = sp.h;
  const ctx = c.getContext("2d");
  const img = ctx.createImageData(sp.w, sp.h);
  const rgb = sp.palette.map((p) => (p.startsWith("#") ? hexRgb(p) : null));
  for (let i = 0; i < sp.px.length; i++) {
    const p = sp.px[i];
    if (!p || !rgb[p]) continue;
    img.data[i * 4] = rgb[p][0];
    img.data[i * 4 + 1] = rgb[p][1];
    img.data[i * 4 + 2] = rgb[p][2];
    img.data[i * 4 + 3] = 255;
  }
  ctx.putImageData(img, 0, 0);
  spriteCanvases.set(sp, c);
  return c;
}

const sameCell = (a, b) => a && b && a.x === b.x && a.y === b.y;
const roundCell = (a) => ({ x: Math.round(a.x), y: Math.round(a.y) });

// ------------------------------------------------------------------ the scene

export class OfficeScene {
  /** opts: {onSelectAgent(id), onHotspot(kind), onError(err), reducedMotion} */
  constructor(canvas, opts = {}) {
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("no 2D canvas context");
    this.canvas = canvas;
    this.ctx = ctx;
    this.opts = opts;
    this.reduced = !!opts.reducedMotion;
    this.buf = document.createElement("canvas");
    this.bctx = this.buf.getContext("2d");
    this.agents = {};
    this.map = buildMap({});
    this.mapKey = "";
    this.actors = new Map();
    this.places = {};
    this.view = null;
    this.bubbles = {};
    this.files = {}; // agent id -> the file it last created or edited (workspace.changed)
    this.sandboxes = 0;
    this.speed = 1;
    this.selected = null;
    this.following = null;
    this.zoomStep = 0;
    this.cam = null; // world point at the centre of the canvas; null = fit
    this.userCam = false; // the owner panned or zoomed: keep their view on refits
    this.t = 0;
    this.raf = 0;
    this.timer = 0;
    this.lastFrame = 0;
    this.failed = false;
    this.light = lightFor("day");
    this.display = { ...DEFAULT_DISPLAY };
    this.cat = null; // the office cat: {x, y, dir, path, restUntil, pose, heartUntil}
    this.camGoal = null; // where a follow is easing the camera to
    this._bind();
    this.resize();
  }

  // ---- public API

  /** Show this view. jump: a reload or replay scrub (snap, no walks or errands).
   *  speed: walking speed multiplier (replay). sandboxes: running sandbox count. */
  update(v, { jump = false, speed = 1, sandboxes = 0 } = {}) {
    this.speed = Math.max(0.25, speed || 1);
    this.sandboxes = sandboxes | 0;
    this.agents = v.agents;
    const key = layoutKey(v.agents);
    if (key !== this.mapKey) {
      this.map = buildMap(v.agents);
      this.mapKey = key;
      this._fit(true); // new size: refit the zoom; keep the view only if the owner moved it
    }
    const snap = jump || this.reduced || this.view === null;
    const errands = snap ? [] : errandsBetween(this.view, v);
    this.places = placesOf(v, this.map);
    this.bubbles = bubblesOf(v);
    const frozen = v.killed && !ENDED.has(v.status);

    for (const a of Object.values(v.agents)) {
      const place = this.places[a.id];
      let actor = this.actors.get(a.id);
      if (!actor) {
        if (place.where === "gone" && snap) continue; // retired before we ever saw them
        const start = snap || !place.seat ? place.seat || this.map.entrance : this.map.entrance;
        actor = {
          id: a.id, name: a.name, role: a.role, x: start.x, y: start.y, dir: "s",
          path: [], stops: [], waitUntil: 0, place: null, shirt: "", seed: a.id, gone: false,
          note: null,
        };
        this.actors.set(a.id, actor);
      }
      actor.name = a.name;
      actor.role = a.role;
      actor.agent = a;
      actor.shirt = teamSwatch(a.team, a.protected).shirt;
      const target = place.where === "gone" ? this.map.exit : place.seat;
      const changed = !actor.place || actor.place.where !== place.where || !sameCell(actor.place.seat, place.seat);
      actor.place = place;
      if (snap) {
        actor.path = [];
        actor.stops = [];
        if (place.where === "gone") {
          this.actors.delete(a.id);
          continue;
        }
        if (target) Object.assign(actor, { x: target.x, y: target.y, dir: target.facing || "s" });
      } else if (frozen) {
        actor.path = [];
        actor.stops = [];
      } else if (changed && target) {
        actor.stops = [];
        this._walk(actor, target);
      }
    }
    // agents no longer in the view (a different run): drop them
    for (const id of [...this.actors.keys()]) if (!v.agents[id]) this.actors.delete(id);

    const ended = ENDED.has(v.status);
    for (const e of ended ? [] : errands) {
      const actor = this.actors.get(e.agentId);
      const to = this.map.desks[e.toAgentId];
      if (!actor || !to || frozen) continue;
      const near = this._beside(to);
      if (!near) continue;
      // only the latest errand counts: a busy run must not leave a backlog of walks
      const stop = { cell: near, icon: e.kind === "memo" ? "memo" : "working" };
      actor.stops = actor.waitUntil && actor.stops.length ? [actor.stops[0], stop] : [stop];
      if (!actor.waitUntil) this._nextStop(actor);
    }
    if (ended) {
      // the run is over: everyone drops their errands and goes back to their seat
      for (const actor of this.actors.values()) {
        if (!actor.stops.length && !actor.waitUntil) continue;
        actor.stops = [];
        actor.waitUntil = 0;
        actor.note = null;
        this._nextStop(actor);
      }
    }
    this.view = v;
    this._wake();
  }

  setSelected(id) {
    this.selected = id;
    this._wake();
  }

  follow(id) {
    this.following = id;
    if (id) this.userCam = true;
    this._wake();
  }

  /** {agentId: path}: each agent's current file, shown on its desk while it sits there. */
  setFiles(files) {
    const next = files || {};
    const same = Object.keys(next).length === Object.keys(this.files).length &&
      Object.entries(next).every(([k, f]) => this.files[k] === f);
    if (same) return;
    this.files = { ...next };
    this._wake();
  }

  /** Time-of-day light (iso/ambience.js lightFor). */
  setLight(light) {
    if (light && light !== this.light) {
      this.light = light;
      this._wake();
    }
  }

  /** Display preferences: {names, bubbles, pet, idleLife} (see prefs.js). */
  setDisplay(d) {
    this.display = { ...this.display, ...d };
    if (!this.display.pet) this.cat = null;
    this._wake();
  }

  resize() {
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(1, Math.round(this.canvas.clientWidth * dpr));
    const h = Math.max(1, Math.round(this.canvas.clientHeight * dpr));
    if (this.canvas.width !== w || this.canvas.height !== h) {
      this.canvas.width = w;
      this.canvas.height = h;
    }
    this._fit(true);
    this._wake();
  }

  /** Back to the whole office in view (zoom, pan and follow reset). */
  fit() {
    this.zoomStep = 0;
    this.following = null;
    this.cam = null;
    this.userCam = false;
    this._fit();
    this._wake();
  }

  zoomBy(delta) {
    this.zoomStep = Math.max(-1, Math.min(3, this.zoomStep + delta));
    this.userCam = true;
    this._fit(true);
    this._wake();
  }

  destroy() {
    cancelAnimationFrame(this.raf);
    clearTimeout(this.timer);
    this._unbind();
    this.actors.clear();
  }

  // ---- movement

  _walk(actor, target) {
    const from = roundCell(actor);
    const path = findPath(this.map.blocked, from, target);
    if (!path || path.length <= 1) {
      // no way there (teleport) or already there: arrive now, so a leaver at the door
      // disappears and an errand at the spot starts its pause
      Object.assign(actor, { x: target.x, y: target.y, dir: target.facing || actor.dir, path: [] });
      this._arrived(actor);
      return;
    }
    actor.path = path.slice(1);
  }

  /** A walkable cell beside a seat (where a visitor stands). */
  _beside(seat) {
    for (const [dx, dy] of [[0, 1], [1, 0], [-1, 0], [0, -1]]) {
      const c = { x: seat.x + dx, y: seat.y + dy };
      if (c.y >= 0 && c.x >= 0 && c.y < this.map.rows && c.x < this.map.cols && !this.map.blocked[c.y][c.x]) return c;
    }
    return null;
  }

  _nextStop(actor) {
    const stop = actor.stops[0];
    if (stop) {
      this._walk(actor, stop.cell);
      return;
    }
    const seat = actor.place && (actor.place.where === "gone" ? this.map.exit : actor.place.seat);
    if (seat) this._walk(actor, seat);
  }

  _step(dt) {
    let moving = this._stepCat(dt);
    if (this.following && this.camGoal && this.cam) {
      const k = Math.min(1, dt * FOLLOW_EASE);
      const dx = this.camGoal.x - this.cam.x;
      const dy = this.camGoal.y - this.cam.y;
      this.cam = { x: this.cam.x + dx * k, y: this.cam.y + dy * k };
      if (Math.abs(dx) + Math.abs(dy) > 0.5) moving = true;
    }
    for (const actor of [...this.actors.values()]) {
      if (actor.waitUntil) {
        if (this.t < actor.waitUntil) {
          moving = true;
          continue;
        }
        actor.waitUntil = 0;
        actor.note = null;
        actor.stops.shift();
        this._nextStop(actor);
      }
      if (!actor.path.length) continue;
      moving = true;
      let budget = WALK_CELLS_PER_S * this.speed * dt;
      while (budget > 0 && actor.path.length) {
        const next = actor.path[0];
        const dx = next.x - actor.x;
        const dy = next.y - actor.y;
        const dist = Math.abs(dx) + Math.abs(dy);
        if (dist > 0) actor.dir = facingOf(actor, next);
        if (dist <= budget) {
          actor.x = next.x;
          actor.y = next.y;
          budget -= dist;
          actor.path.shift();
        } else {
          actor.x += (dx / dist) * budget;
          actor.y += (dy / dist) * budget;
          budget = 0;
        }
      }
      if (!actor.path.length) this._arrived(actor);
    }
    return moving;
  }

  // ---- the office cat: strolls between the rooms, naps, and likes being clicked

  _catCells() {
    const m = this.map;
    if (this._catCellsKey === this.mapKey && this._catCellsList) return this._catCellsList;
    const out = [];
    for (const a of m.areas) {
      if (!CAT_ROOMS.has(a.id)) continue;
      for (let y = a.y; y < a.y + a.h && y < m.rows; y++) {
        for (let x = a.x; x < a.x + a.w && x < m.cols; x++) if (!m.blocked[y][x]) out.push({ x, y });
      }
    }
    this._catCellsKey = this.mapKey;
    this._catCellsList = out;
    return out;
  }

  _stepCat(dt) {
    if (!this.display.pet || !this.view) return false;
    const cells = this._catCells();
    if (!cells.length) return false;
    if (!this.cat) {
      const home = cells[Math.floor(cells.length / 2)];
      this.cat = { x: home.x, y: home.y, dir: "s", path: [], restUntil: this.t + 2, pose: "loaf", heartUntil: 0 };
    }
    const c = this.cat;
    if (this.reduced) return false;
    if (!c.path.length) {
      if (this.t < c.restUntil) return false;
      const to = cells[Math.floor(Math.random() * cells.length)];
      const path = findPath(this.map.blocked, roundCell(c), to);
      c.path = path ? path.slice(1, 1 + 14) : []; // short strolls
      c.restUntil = this.t + CAT_REST_S[0] + Math.random() * (CAT_REST_S[1] - CAT_REST_S[0]);
      c.pose = Math.random() < 0.5 ? "sit" : "loaf";
      if (!c.path.length) return false;
    }
    let budget = CAT_CELLS_PER_S * dt;
    while (budget > 0 && c.path.length) {
      const next = c.path[0];
      const dx = next.x - c.x;
      const dy = next.y - c.y;
      const dist = Math.abs(dx) + Math.abs(dy);
      if (dist > 0) c.dir = facingOf(c, next);
      if (dist <= budget) {
        c.x = next.x;
        c.y = next.y;
        budget -= dist;
        c.path.shift();
      } else {
        c.x += (dx / dist) * budget;
        c.y += (dy / dist) * budget;
        budget = 0;
      }
    }
    return true;
  }

  _catSprite() {
    const c = this.cat;
    const f = catFrames();
    if (c.path.length) return f.walk[c.dir][Math.floor(this.t * 6) % 2];
    return f[c.pose][c.dir][0];
  }

  /** Pet the cat: it purrs (a heart) and stays put for a while. */
  pet() {
    if (!this.cat) return;
    this.cat.heartUntil = this.t + 2.2;
    this.cat.path = [];
    this.cat.pose = "sit";
    this.cat.restUntil = this.t + 6;
    this._wake();
  }

  _arrived(actor) {
    const stop = actor.stops[0];
    if (stop && sameCell(roundCell(actor), stop.cell)) {
      actor.note = stop.icon;
      actor.waitUntil = this.t + ERRAND_PAUSE_MS / 1000;
      return;
    }
    if (stop) {
      this._nextStop(actor); // an errand queued while walking elsewhere: go now
      return;
    }
    const p = actor.place;
    if (p && p.where === "gone") {
      this.actors.delete(actor.id);
      return;
    }
    if (p && p.seat) actor.dir = p.seat.facing;
  }

  // ---- camera

  /** The building's screen extent: the back corner's wall top to the front corner's slab,
   *  the left corner to the right corner, with a little margin. */
  _worldBounds() {
    const { cols, rows } = this.map;
    const back = toScreen({ x: -0.5, y: -0.5 });
    const left = toScreen({ x: -0.5, y: rows - 0.5 });
    const right = toScreen({ x: cols - 0.5, y: -0.5 });
    const front = toScreen({ x: cols - 0.5, y: rows - 0.5 });
    const m = 8;
    return { x0: left.sx - m, x1: right.sx + m, y0: back.sy - WALL_H - m, y1: front.sy + SLAB_D + m };
  }

  _fit(keepCam = false) {
    const b = this._worldBounds();
    const ww = b.x1 - b.x0;
    const wh = b.y1 - b.y0;
    // The whole building fits the canvas, centred on the lawn. Nearest-neighbour scaling
    // keeps the pixels crisp at any factor; zooming in steps by whole factors.
    const fit = Math.min(this.canvas.width / ww, this.canvas.height / wh);
    this.zoom = this.zoomStep > 0 ? Math.floor(fit) + this.zoomStep
      : this.zoomStep < 0 ? fit * 0.75 : fit;
    if (!keepCam || !this.cam || !this.userCam) {
      this.cam = { x: (b.x0 + b.x1) / 2, y: (b.y0 + b.y1) / 2 };
    }
    this.buf.width = Math.ceil(this.canvas.width / this.zoom);
    this.buf.height = Math.ceil(this.canvas.height / this.zoom);
  }

  /** World point of the buffer's top-left pixel. */
  _origin() {
    if (this.following) {
      const a = this.actors.get(this.following);
      if (a) {
        const p = feet(a.x, a.y);
        this.camGoal = { x: p.sx, y: p.sy - 12 };
        if (this.reduced || !this.cam) this.cam = { ...this.camGoal };
      }
    }
    return { x: Math.round(this.cam.x - this.buf.width / 2), y: Math.round(this.cam.y - this.buf.height / 2) };
  }

  // ---- loop

  _wake() {
    if (this.failed || this.raf || document.hidden) return;
    clearTimeout(this.timer);
    this.timer = 0;
    this.raf = requestAnimationFrame((ts) => this._frame(ts));
  }

  _frame(ts) {
    this.raf = 0;
    const dt = this.lastFrame ? Math.min(0.1, (ts - this.lastFrame) / 1000) : 0;
    this.lastFrame = ts;
    this.t += dt;
    let moving = false;
    try {
      moving = this._step(dt);
      this._draw();
    } catch (err) {
      this.failed = true;
      if (this.opts.onError) this.opts.onError(err);
      return;
    }
    if (document.hidden) {
      this.lastFrame = 0;
      return;
    }
    if (moving) {
      this.timer = setTimeout(() => this._wake(), 1000 / FPS);
    } else if (!this.reduced && this._ambient()) {
      this.lastFrame = 0;
      this.timer = setTimeout(() => this._wake(), AMBIENT_MS);
    } else {
      this.lastFrame = 0; // asleep until the next update, click or resize
    }
  }

  /** Something still animates in place (typing, an alarm, a selection pulse). */
  _ambient() {
    const v = this.view;
    if (this.cat && this.display.pet) return true; // the cat's naps end on their own
    if (!v || ENDED.has(v.status)) return !!this.selected;
    if (v.killed) return true;
    if (this.display.idleLife) {
      for (const a of this.actors.values()) if (a.place && a.place.where === "break") return true;
    }
    for (const a of this.actors.values()) if (a.place && a.place.pose === "type") return true;
    return !!this.selected;
  }

  // ---- drawing

  _draw() {
    const b = this.bctx;
    const o = this._origin();
    b.imageSmoothingEnabled = false;
    const L = this.light;
    b.fillStyle = L.lawn;
    b.fillRect(0, 0, this.buf.width, this.buf.height);
    // a sparse lawn texture, fixed to the world so it pans with the building
    b.fillStyle = L.lawnDot;
    for (let y = -((o.y % 12) + 12) % 12; y < this.buf.height; y += 12) {
      const row = Math.floor((y + o.y) / 12);
      for (let x = -((o.x % 16) + 16) % 16 + (row & 1) * 8; x < this.buf.width; x += 16) b.fillRect(x, y, 2, 1);
    }
    const put = (sp, wx, wy) => {
      b.drawImage(spriteCanvas(sp), Math.round(wx - o.x - sp.ox), Math.round(wy - o.y - sp.oy));
    };
    const m = this.map;

    // the floor, with the slab's edge showing under the two open front sides
    for (let y = 0; y < m.rows; y++) {
      for (let x = 0; x < m.cols; x++) {
        const p = toScreen({ x, y });
        if (x === m.cols - 1) put(edgeSprite("x"), p.sx, p.sy);
        if (y === m.rows - 1) put(edgeSprite("y"), p.sx, p.sy);
        put(tileSprite(m.floor[y][x], (x + y) & 1), p.sx, p.sy);
      }
    }
    // rugs lie on the floor; lamp light pools on it after dark
    for (const r of m.rugs || []) {
      const p = toScreen({ x: r.x + (r.w - 1) / 2, y: r.y + (r.h - 1) / 2 });
      put(rugSprite(r.w, r.h, r.color, r.round), p.sx, p.sy);
    }
    if (L.lamps) {
      b.save();
      b.globalAlpha = 0.45;
      for (const f of m.furniture) {
        if (f.kind !== "lamp") continue;
        const p = toScreen({ x: f.x, y: f.y });
        put(glowSprite(1.8), p.sx, p.sy);
      }
      b.restore();
    }
    // team colour: a rug-coloured border along each team area's front edges
    for (const area of m.areas) {
      if (!area.id.startsWith("team:")) continue;
      const sw = teamSwatch(area.label);
      b.fillStyle = sw.rug;
      const line = (c0, c1) => {
        const p0 = toScreen(c0);
        const p1 = toScreen(c1);
        const n = Math.max(Math.abs(p1.sx - p0.sx), 1);
        for (let i = 0; i <= n; i++) {
          const t = i / n;
          b.fillRect(Math.round(p0.sx + (p1.sx - p0.sx) * t - o.x), Math.round(p0.sy + (p1.sy - p0.sy) * t - o.y) - 8, 1, 2);
        }
      };
      const x0 = area.x - 0.45;
      const x1 = area.x + area.w - 0.55;
      const y0 = area.y - 0.45;
      const y1 = area.y + area.h - 0.55;
      line({ x: x0, y: y1 }, { x: x1, y: y1 });
      line({ x: x1, y: y0 }, { x: x1, y: y1 });
      line({ x: x0, y: y0 }, { x: x0, y: y1 });
      line({ x: x0, y: y0 }, { x: x1, y: y0 });
    }
    // selection ring under the selected agent's feet
    const sel = this.selected && this.actors.get(this.selected);
    if (sel) {
      const p = feet(sel.x, sel.y);
      const pulse = Math.floor(this.t * 4) % 2;
      b.strokeStyle = pulse ? "#ffd84a" : "#fff3b0";
      b.lineWidth = 1;
      b.beginPath();
      b.ellipse(Math.round(p.sx - o.x) + 0.5, Math.round(p.sy - o.y) + 0.5, 10, 5, 0, 0, Math.PI * 2);
      b.stroke();
    }

    // walls on the two back edges (always behind everything else)
    for (const w of m.walls) {
      const cell = w.side === "back" ? { x: w.x, y: 0 } : { x: 0, y: w.y };
      const p = toScreen(cell);
      put(wallSprite(w.side, w.kind, L), p.sx, p.sy);
    }

    // furniture and people, back to front
    const items = [];
    for (const f of m.furniture) {
      const c = furnitureCentre(f);
      items.push({ d: depthOf(c.x, c.y, 0), draw: () => {
        const p = furnitureAnchor(f);
        put(furnitureSprite(f.kind, this._furnOpts(f)), p.sx, p.sy);
      } });
    }
    const owner = m.ownerSeat;
    items.push({ d: depthOf(owner.x, owner.y, 0.5), draw: () => {
      const p = feet(owner.x, owner.y);
      put(furnitureSprite("chair"), p.sx, p.sy);
    } });
    items.push({ d: depthOf(owner.x, owner.y, 1), draw: () => {
      const [dx, dy] = DIR_STEP[owner.facing];
      const p = feet(owner.x + dx * 0.15, owner.y + dy * 0.15);
      const frames = characterFrames("owner", OWNER.shirt);
      put(frames.sit[owner.facing][0], p.sx, p.sy - SEAT_LIFT);
    } });
    for (const a of this.actors.values()) {
      const seated = this._seated(a);
      if (seated) {
        items.push({ d: depthOf(a.x, a.y, 0.5), draw: () => {
          const p = feet(a.x, a.y);
          put(furnitureSprite("chair"), p.sx, p.sy);
        } });
      }
      items.push({ d: depthOf(a.x, a.y, 1), draw: () => {
        const [dx, dy] = seated ? DIR_STEP[a.dir] || [0, 0] : [0, 0];
        const p = feet(a.x + dx * 0.15, a.y + dy * 0.15);
        put(this._actorSprite(a), p.sx, p.sy - (seated ? SEAT_LIFT : 0));
      } });
    }
    if (this.cat && this.display.pet) {
      const c = this.cat;
      items.push({ d: depthOf(c.x, c.y, 0.8), draw: () => {
        const p = feet(c.x, c.y);
        put(this._catSprite(), p.sx, p.sy);
      } });
    }
    items.sort((p, q) => p.d - q.d);
    for (const it of items) it.draw();

    // evening and night: a colour wash over the building (icons and text stay bright)
    if (L.wash) {
      b.fillStyle = L.wash;
      b.fillRect(0, 0, this.buf.width, this.buf.height);
    }

    // icons over heads (pixel layer)
    for (const a of this.actors.values()) {
      let icon = a.note || (a.path.length ? null : a.place && a.place.icon);
      if (icon === "idle" && !a.note && a.place.where === "break" && this.display.idleLife && !this.reduced) {
        icon = idleLifeIcon(a.id, this.t);
      }
      if (!icon) continue;
      const seated = this._seated(a);
      const [dx, dy] = seated ? DIR_STEP[a.dir] || [0, 0] : [0, 0];
      const p = feet(a.x + dx * 0.3, a.y + dy * 0.3);
      const bob = icon === "alarm" || icon === "blocked" ? Math.floor(this.t * 3) % 2 : 0;
      put(iconSprite(icon), p.sx, p.sy - (seated ? 29 + SEAT_LIFT - 7 : 25) - bob);
    }

    if (this.cat && this.display.pet && this.t < this.cat.heartUntil) {
      const p = feet(this.cat.x, this.cat.y);
      put(iconSprite("heart"), p.sx, p.sy - 12 - (Math.floor(this.t * 3) % 2));
    }

    // the kill switch: a pulsing red wash
    const v = this.view;
    if (v && v.killed && !ENDED.has(v.status)) {
      b.fillStyle = `rgba(215, 48, 58, ${0.12 + 0.1 * (Math.floor(this.t * 2) % 2)})`;
      b.fillRect(0, 0, this.buf.width, this.buf.height);
    }

    // scale the pixel buffer up, then crisp text on top
    const c = this.ctx;
    c.imageSmoothingEnabled = false;
    c.drawImage(this.buf, 0, 0, this.buf.width * this.zoom, this.buf.height * this.zoom);
    this._drawText(o);
  }

  _furnOpts(f) {
    const size = { w: f.w, h: f.h };
    if (f.kind === "desk" || f.kind === "ceo_desk") {
      if (f.id === "owner") return { ...size, screen: "idle" };
      const p = this.places[f.id];
      if (!p || p.where === "gone") return { ...size, screen: "off" };
      return { ...size, screen: p.where === "desk" && p.pose === "type" ? "working" : p.icon === "blocked" ? "blocked" : "idle" };
    }
    if (f.kind === "rack") return { ...size, on: f.id === "rack0" ? Math.min(4, this.sandboxes) : Math.max(0, Math.min(4, this.sandboxes - 4)) };
    if (f.kind === "memo_board") return { ...size, count: Math.min(5, this.view ? this.view.memos.length : 0) };
    if (f.kind === "lamp") return { ...size, lit: !!this.light.lamps };
    if (f.kind === "arcade") return { ...size, lit: true };
    if (f.kind === "beanbag") return { ...size, color: f.color };
    return size;
  }

  /** Sitting on a chair at their seat (not walking, not on an errand stop). */
  _seated(a) {
    if (a.path.length || a.waitUntil || !a.place || !a.place.seat) return false;
    if (a.place.pose !== "sit" && a.place.pose !== "type") return false;
    return Math.abs(a.x - a.place.seat.x) < 0.01 && Math.abs(a.y - a.place.seat.y) < 0.01;
  }

  _actorSprite(a) {
    const frames = characterFrames(a.seed, a.shirt);
    const walking = a.path.length > 0;
    const pose = walking ? "walk" : a.waitUntil ? "stand" : (a.place && a.place.pose) || "stand";
    const list = frames[pose][a.dir] || frames.stand.s;
    if (this.reduced && !walking) return list[0];
    const rate = pose === "walk" ? 8 : pose === "type" ? 4 : 0.6;
    return list[Math.floor(this.t * rate) % list.length];
  }

  _drawText(o) {
    const c = this.ctx;
    const z = this.zoom;
    const toDev = (wx, wy) => [Math.round((wx - o.x) * z), Math.round((wy - o.y) * z)];
    const size = Math.max(10, Math.round(5.5 * Math.min(z, 3)));
    c.textBaseline = "middle";
    c.textAlign = "center";

    // area signs
    c.font = `${Math.round(size * 1.05)}px ${PIXEL_FONT}`;
    for (const area of this.map.areas) {
      const text = area.label.length > 26 ? `${area.label.slice(0, 25)}…` : area.label;
      // on the floor at the area's front-left corner
      const p = toScreen({ x: area.x + 0.6, y: area.y + area.h - 1 });
      const [dx, dy] = toDev(p.sx, p.sy + 2);
      const w = c.measureText(text).width + size * 0.8;
      const team = area.id.startsWith("team:");
      label(c, text, dx + w / 2 - size, dy, team ? "#1d1b2f" : "#fbf6ea",
        team ? teamSwatch(area.label).rug : "rgba(74,46,34,.82)", size);
    }
    const v = this.view;
    if (v && v.hiring_frozen) {
      const p = toScreen(this.map.entrance);
      const [dx, dy] = toDev(p.sx, p.sy - 20);
      label(c, "HIRING FREEZE", dx + size * 4, dy, "#1d1b2f", "#ffd84a", size);
    }

    // name tags and bubbles
    c.font = `${size}px ${PIXEL_FONT}`;
    const people = [...this.actors.values()].sort((a, b) => depthOf(a.x, a.y) - depthOf(b.x, b.y));
    const owner = this.map.ownerSeat;
    const op = feet(owner.x, owner.y);
    const [ox, oy] = toDev(op.sx, op.sy + 7);
    label(c, "You", ox, oy, "#ffffff", "#2a4fae", size);
    for (const a of people) {
      const selected = a.id === this.selected;
      if (!this.display.names && !selected) continue;
      const p = feet(a.x, a.y);
      const [dx, dy] = toDev(p.sx, p.sy + 7);
      label(c, a.name, dx, dy, selected ? "#1d1b2f" : "#fbf6ea", selected ? "#ffd84a" : "rgba(58,42,42,.8)", size);
      const file = this.files[a.id];
      if (file && !a.path.length && this._seated(a)) label(c, fileTag(file), dx, dy + Math.round(size * 1.7), "#dff3ff", "rgba(29,27,47,.78)", size);
    }
    // bubbles last, so no name tag covers them. Nearest people keep their spot; a bubble
    // that would overlap one already placed moves up above it, on a longer tail.
    const placed = [];
    for (const a of this.display.bubbles ? [...people].reverse() : []) {
      const text = !a.path.length && this.bubbles[a.id];
      if (!text) continue;
      const p = feet(a.x, a.y);
      const [hx, hy] = toDev(p.sx, p.sy - (this._seated(a) ? 30 + SEAT_LIFT : 32));
      const box = bubbleBox(c, text, hx, hy, size);
      for (let moved = true; moved;) {
        moved = false;
        for (const q of placed) {
          const gap = 3;
          if (box.x < q.x + q.w + gap && q.x < box.x + box.w + gap && box.y < q.y + q.h + gap && q.y < box.y + box.h + gap) {
            box.y = q.y - box.h - gap;
            moved = true;
          }
        }
      }
      placed.push({ ...box, text, hx, hy });
    }
    for (const b of placed.reverse()) bubbleAt(c, b, size);
  }

  // ---- input

  _bind() {
    this._onDown = (e) => {
      this.drag = { x: e.clientX, y: e.clientY, cam: { ...this.cam }, moved: false };
    };
    this._onMove = (e) => {
      if (this.drag && e.buttons) {
        const dpr = window.devicePixelRatio || 1;
        const dx = (e.clientX - this.drag.x) * dpr / this.zoom;
        const dy = (e.clientY - this.drag.y) * dpr / this.zoom;
        if (Math.abs(dx) + Math.abs(dy) > 2) this.drag.moved = true;
        if (this.drag.moved) {
          this.following = null;
          this.userCam = true;
          this.cam = { x: this.drag.cam.x - dx, y: this.drag.cam.y - dy };
          this._wake();
        }
        return;
      }
      const hit = this._hit(e);
      this.canvas.style.cursor = hit ? "pointer" : "grab";
      if (this.opts.onHover) {
        this.canvas.title = "";
        this.opts.onHover(hit, { x: e.clientX, y: e.clientY });
      } else {
        this.canvas.title = hit && hit.agent ? this._describe(hit.agent) : hit ? hit.label : "";
      }
    };
    this._onLeave = () => {
      if (this.opts.onHover) this.opts.onHover(null, null);
    };
    this._onUp = (e) => {
      const drag = this.drag;
      this.drag = null;
      if (drag && drag.moved) return;
      const hit = this._hit(e);
      if (!hit) return;
      if (hit.cat) this.pet();
      else if (hit.agent && this.opts.onSelectAgent) this.opts.onSelectAgent(hit.agent.id);
      else if (hit.hotspot && this.opts.onHotspot) this.opts.onHotspot(hit.hotspot);
    };
    this._onDbl = (e) => {
      const hit = this._hit(e);
      this.follow(hit && hit.agent ? hit.agent.id : null);
    };
    this._onWheel = (e) => {
      e.preventDefault();
      this.zoomBy(e.deltaY < 0 ? 1 : -1);
    };
    this._onVis = () => {
      if (!document.hidden) this._wake();
    };
    this._onResize = () => this.resize();
    this.canvas.addEventListener("pointerdown", this._onDown);
    this.canvas.addEventListener("pointermove", this._onMove);
    this.canvas.addEventListener("pointerleave", this._onLeave);
    this.canvas.addEventListener("pointerup", this._onUp);
    this.canvas.addEventListener("dblclick", this._onDbl);
    this.canvas.addEventListener("wheel", this._onWheel, { passive: false });
    document.addEventListener("visibilitychange", this._onVis);
    if (typeof ResizeObserver !== "undefined") {
      this.ro = new ResizeObserver(this._onResize);
      this.ro.observe(this.canvas);
    } else {
      window.addEventListener("resize", this._onResize);
    }
  }

  _unbind() {
    this.canvas.removeEventListener("pointerdown", this._onDown);
    this.canvas.removeEventListener("pointermove", this._onMove);
    this.canvas.removeEventListener("pointerleave", this._onLeave);
    this.canvas.removeEventListener("pointerup", this._onUp);
    this.canvas.removeEventListener("dblclick", this._onDbl);
    this.canvas.removeEventListener("wheel", this._onWheel);
    document.removeEventListener("visibilitychange", this._onVis);
    if (this.ro) this.ro.disconnect();
    else window.removeEventListener("resize", this._onResize);
  }

  _describe(a) {
    const p = a.place || {};
    const where = { desk: "at the desk", meeting: "in the meeting", break: "in the break room", gone: "leaving" }[p.where] || "";
    const st = a.agent ? a.agent.activity : "";
    return `${a.name}, ${a.role}: ${st}${where ? ` (${where})` : ""}`;
  }

  /** What is under a pointer event: {agent} or {hotspot, label} or null. */
  _hit(e) {
    const rect = this.canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const o = this._origin();
    const wx = ((e.clientX - rect.left) * dpr) / this.zoom + o.x;
    const wy = ((e.clientY - rect.top) * dpr) / this.zoom + o.y;
    const people = [...this.actors.values()].sort((a, b) => depthOf(b.x, b.y) - depthOf(a.x, a.y));
    for (const a of people) {
      const sp = this._actorSprite(a);
      const p = feet(a.x, a.y);
      const lift = this._seated(a) ? SEAT_LIFT : 0;
      const x0 = p.sx - sp.ox;
      const y0 = p.sy - lift - sp.oy;
      if (wx >= x0 && wx < x0 + sp.w && wy >= y0 && wy < y0 + sp.h) return { agent: a };
    }
    if (this.cat && this.display.pet) {
      const sp = this._catSprite();
      const p = feet(this.cat.x, this.cat.y);
      const x0 = p.sx - sp.ox - 2;
      const y0 = p.sy - sp.oy - 2;
      if (wx >= x0 && wx < x0 + sp.w + 4 && wy >= y0 && wy < y0 + sp.h + 4) return { cat: true, label: "The office cat: click to pet" };
    }
    // tall things (boards, desks) are hit where they are drawn, not by the floor cell
    const depth = (f) => {
      const c = furnitureCentre(f);
      return depthOf(c.x, c.y);
    };
    const furn = [...this.map.furniture].sort((a, b) => depth(b) - depth(a));
    for (const f of furn) {
      const h = this.map.hotspots.find((s) => f.x >= s.x && f.x < s.x + s.w && f.y >= s.y && f.y < s.y + s.h && s.kind !== "meeting");
      if (!h) continue;
      const sp = furnitureSprite(f.kind, this._furnOpts(f));
      const p = furnitureAnchor(f);
      const x0 = p.sx - sp.ox;
      const y0 = p.sy - sp.oy;
      if (wx >= x0 && wx < x0 + sp.w && wy >= y0 && wy < y0 + sp.h) return this._hotspotHit(h.kind);
    }
    const cell = toCell(wx, wy);
    for (const h of this.map.hotspots) {
      if (cell.x >= h.x && cell.x < h.x + h.w && cell.y >= h.y && cell.y < h.y + h.h) return this._hotspotHit(h.kind);
    }
    return null;
  }

  _hotspotHit(kind) {
    const label = {
      kanban: "Task board: open the activity feed", memo_board: "Memo board: open memos",
      meeting: "Meeting room: open the meeting", owner: "Your seat: open what needs you",
    }[kind];
    return { hotspot: kind, label };
  }
}

// ------------------------------------------------------------------ text helpers

/** A desk's file tag: the file name, with its folder when short ("src/app.py"). */
export function fileTag(path) {
  const parts = String(path || "").split("/").filter(Boolean);
  const tail = parts.slice(-2).join("/");
  const text = tail.length <= 24 ? tail : parts[parts.length - 1] || "";
  return text.length <= 24 ? text : `${text.slice(0, 11)}…${text.slice(-12)}`;
}

function label(c, text, x, y, fg, bg, size) {
  const w = Math.ceil(c.measureText(text).width) + Math.round(size * 0.8);
  const h = Math.round(size * 1.5);
  c.fillStyle = bg;
  c.fillRect(Math.round(x - w / 2), Math.round(y - h / 2), w, h);
  c.fillStyle = fg;
  c.fillText(text, x, y + 1);
}

/** Where a speech bubble for `text` goes when its tail points down at the head (hx, hy):
 *  {x, y, w, h} in device pixels. */
function bubbleBox(c, text, hx, hy, size) {
  const pad = Math.round(size * 0.7);
  const w = Math.min(Math.ceil(c.measureText(text).width) + pad * 2, size * 22);
  const h = Math.round(size * 1.8);
  const tail = Math.round(size * 0.6);
  return { x: Math.round(hx - w / 2), y: Math.round(hy - h - tail), w, h };
}

/** A rounded speech bubble with a dark outline; its tail reaches down to the head. */
function bubbleAt(c, b, size) {
  const { x: bx, y: by, w, h, hx, hy, text } = b;
  const r = Math.round(h / 2.4);
  const tw = Math.round(size * 0.5);
  const shape = () => {
    c.beginPath();
    if (c.roundRect) c.roundRect(bx, by, w, h, r);
    else c.rect(bx, by, w, h);
    c.moveTo(hx - tw, by + h - 1);
    c.lineTo(hx - tw * 0.3, hy);
    c.lineTo(hx + tw, by + h - 1);
  };
  c.lineJoin = "round";
  c.lineWidth = Math.max(2, Math.round(size / 6));
  c.strokeStyle = "#3a2a2a";
  shape();
  c.stroke();
  c.fillStyle = "#ffffff";
  shape();
  c.fill();
  c.fillStyle = "#2a4fae";
  c.save();
  c.beginPath();
  c.rect(bx + 2, by, w - 4, h);
  c.clip();
  c.fillText(text, bx + w / 2, by + h / 2 + 1);
  c.restore();
}
