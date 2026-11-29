// The living office: a pixel-art office (straight-on grid, seen from a little above) where
// agents walk between the places
// iso/behaviour.js says they belong. Owns the animation loop, the camera and click
// hit-testing; everything it shows comes from view(state).

import { OWNER, teamSwatch } from "../sprites.js";
import { WALL_H, characterFrames, furnitureSprite, iconSprite, tileSprite, wallSprite } from "./art.js";
import { bubblesOf, errandsBetween, placesOf } from "./behaviour.js";
import { TILE, depthOf, facingOf, toCell, toScreen } from "./geom.js";
import { buildMap, layoutKey } from "./map.js";
import { findPath } from "./path.js";

const WALK_CELLS_PER_S = 4;
const FPS = 30;
const AMBIENT_MS = 260; // redraw interval when only typing/breathing animates
const ERRAND_PAUSE_MS = 900;
const ENDED = new Set(["finished", "failed", "halted"]);
const PIXEL_FONT = '"Pixelify Sans", "Courier New", monospace';
const DIR_STEP = { e: [1, 0], w: [-1, 0], s: [0, 1], n: [0, -1] };
const SIDE_W = 8; // the side walls' width in world pixels

/** Where a person standing on (fractional) cell x, y touches the ground. */
function feet(x, y) {
  const p = toScreen({ x, y });
  return { sx: p.sx, sy: p.sy + 5 };
}

/** The ground front-centre of a piece of furniture. */
function furnitureAnchor(f) {
  return { sx: (f.x + f.w / 2) * TILE, sy: (f.y + f.h) * TILE - 1 };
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
    this.minRows = 0; // rows that fill the screen's shape at the width's scale
    this.agents = {};
    this.map = buildMap({});
    this.mapKey = "";
    this.actors = new Map();
    this.places = {};
    this.view = null;
    this.bubbles = {};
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
    const key = `${layoutKey(v.agents)}#${this.minRows}`;
    if (key !== this.mapKey) {
      this.map = buildMap(v.agents, { minRows: this.minRows });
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
    const rows = this._rowsToFill();
    if (rows !== this.minRows) {
      this.minRows = rows;
      this.map = buildMap(this.agents, { minRows: rows });
      this.mapKey = `${layoutKey(this.agents)}#${rows}`;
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
    let moving = false;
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

  _worldBounds() {
    const { cols, rows } = this.map;
    return { x0: -SIDE_W, x1: cols * TILE + SIDE_W, y0: -WALL_H, y1: rows * TILE };
  }

  /** Rows (rounded up) that make the office at least as tall as the canvas when it spans
   *  the width: the last lobby row may be cut by the bottom edge, never a dark band. */
  _rowsToFill() {
    const ww = this.map.cols * TILE + 2 * SIDE_W;
    const z = this.canvas.width / ww;
    return Math.max(0, Math.ceil((this.canvas.height / z - WALL_H) / TILE));
  }

  _fit(keepCam = false) {
    const b = this._worldBounds();
    const ww = b.x1 - b.x0;
    const wh = b.y1 - b.y0;
    // The office fills the canvas edge to edge: scaled to the full width (the map has
    // rows enough to reach the bottom), anchored at the back wall. Only when the company
    // needs more rows than the screen holds does it scale down to show everything.
    // Nearest-neighbour scaling keeps the pixels crisp at any factor.
    const wr = this.canvas.width / ww;
    const fills = this.map.rows <= this.minRows;
    const fit = fills ? wr : Math.min(wr, this.canvas.height / wh);
    this.zoom = this.zoomStep > 0 ? Math.floor(fit) + this.zoomStep
      : this.zoomStep < 0 ? fit * 0.75 : fit;
    if (!keepCam || !this.cam || !this.userCam) {
      const viewH = this.canvas.height / this.zoom;
      const top = viewH >= wh ? (b.y0 + b.y1) / 2 : b.y0 + viewH / 2; // top-anchored when cropped
      this.cam = { x: (b.x0 + b.x1) / 2, y: top };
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
        this.cam = { x: p.sx, y: p.sy - 12 };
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
    if (!v || ENDED.has(v.status)) return !!this.selected;
    if (v.killed) return true;
    for (const a of this.actors.values()) if (a.place && a.place.pose === "type") return true;
    return !!this.selected;
  }

  // ---- drawing

  _draw() {
    const b = this.bctx;
    const o = this._origin();
    b.imageSmoothingEnabled = false;
    b.fillStyle = "#26283f";
    b.fillRect(0, 0, this.buf.width, this.buf.height);
    const put = (sp, wx, wy) => {
      b.drawImage(spriteCanvas(sp), Math.round(wx - o.x - sp.ox), Math.round(wy - o.y - sp.oy));
    };
    const m = this.map;
    b.fillStyle = "#3c4266"; // the outer walls' tops, around the floor
    b.fillRect(Math.round(-SIDE_W - o.x), Math.round(-WALL_H - o.y), m.cols * TILE + 2 * SIDE_W, m.rows * TILE + WALL_H + 4);
    for (let y = 0; y < m.rows; y++) {
      for (let x = 0; x < m.cols; x++) put(tileSprite(m.floor[y][x], (x + y) & 1), x * TILE, y * TILE);
    }
    // selection ring under the selected agent's feet
    const sel = this.selected && this.actors.get(this.selected);
    if (sel) {
      const p = feet(sel.x, sel.y);
      const pulse = Math.floor(this.t * 4) % 2;
      b.strokeStyle = pulse ? "#ffd84a" : "#fff3b0";
      b.lineWidth = 1;
      b.strokeRect(Math.round(p.sx - o.x) - 7.5, Math.round(p.sy - o.y) - 3.5, 15, 6);
    }

    // walls (always behind everything else)
    for (const w of m.walls) {
      if (w.side === "back") put(wallSprite("back", w.kind), w.x * TILE, 0);
      else if (w.kind === "corner") put(wallSprite("side", "corner"), w.side === "left" ? -8 : m.cols * TILE, 0);
      else put(wallSprite("side", w.kind), w.side === "left" ? -8 : m.cols * TILE, (w.y + 1) * TILE);
    }

    // furniture and people, back to front
    const items = [];
    for (const f of m.furniture) {
      items.push({ d: depthOf(f.x, f.y + f.h - 1, 0), draw: () => {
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
      const p = feet(owner.x + dx * 0.3, owner.y + dy * 0.3);
      const frames = characterFrames("owner", OWNER.shirt);
      put(frames.sit[owner.facing][0], p.sx, p.sy - 3);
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
        const p = feet(a.x + dx * 0.3, a.y + dy * 0.3);
        put(this._actorSprite(a), p.sx, p.sy - (seated ? 3 : 0));
      } });
    }
    items.sort((p, q) => p.d - q.d);
    for (const it of items) it.draw();

    // icons over heads (pixel layer)
    for (const a of this.actors.values()) {
      const icon = a.note || (a.path.length ? null : a.place && a.place.icon);
      if (!icon) continue;
      const seated = this._seated(a);
      const [dx, dy] = seated ? DIR_STEP[a.dir] || [0, 0] : [0, 0];
      const p = feet(a.x + dx * 0.3, a.y + dy * 0.3);
      const bob = icon === "alarm" || icon === "blocked" ? Math.floor(this.t * 3) % 2 : 0;
      put(iconSprite(icon), p.sx, p.sy - (seated ? 26 : 23) - bob);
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
    if (f.kind === "desk" || f.kind === "ceo_desk") {
      if (f.id === "owner") return { screen: "idle" };
      const p = this.places[f.id];
      if (!p || p.where === "gone") return { screen: "off" };
      return { screen: p.where === "desk" && p.pose === "type" ? "working" : p.icon === "blocked" ? "blocked" : "idle" };
    }
    if (f.kind === "rack") return { on: f.id === "rack0" ? Math.min(4, this.sandboxes) : Math.max(0, Math.min(4, this.sandboxes - 4)) };
    if (f.kind === "memo_board") return { count: Math.min(5, this.view ? this.view.memos.length : 0) };
    return {};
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
    const dpr = window.devicePixelRatio || 1;
    const toDev = (wx, wy) => [Math.round((wx - o.x) * z), Math.round((wy - o.y) * z)];
    const size = Math.max(10, Math.round(5.5 * Math.min(z, 3)));
    c.textBaseline = "middle";
    c.textAlign = "center";

    // area signs
    c.font = `${Math.round(size * 1.05)}px ${PIXEL_FONT}`;
    for (const area of this.map.areas) {
      const text = area.label.length > 26 ? `${area.label.slice(0, 25)}…` : area.label;
      const w = c.measureText(text).width + size * 0.8;
      const [dx, dy] = toDev(area.x * TILE + 2, (area.y + area.h) * TILE - 6);
      label(c, text, dx + w / 2, dy, "#f6f1e4", "rgba(29,27,47,.78)", size);
    }
    const v = this.view;
    if (v && v.hiring_frozen) {
      const [dx, dy] = toDev(10, (this.map.entrance.y + 0.5) * TILE);
      label(c, "HIRING FREEZE", dx + size * 4, dy, "#1d1b2f", "#ffd84a", size);
    }

    // name tags and bubbles
    c.font = `${size}px ${PIXEL_FONT}`;
    const people = [...this.actors.values()].sort((a, b) => depthOf(a.x, a.y) - depthOf(b.x, b.y));
    const owner = this.map.ownerSeat;
    const op = feet(owner.x, owner.y);
    const [ox, oy] = toDev(op.sx, op.sy + 5);
    label(c, "You", ox, oy, "#ffffff", "#2a4fae", size);
    for (const a of people) {
      const p = feet(a.x, a.y);
      const [dx, dy] = toDev(p.sx, p.sy + 5);
      const selected = a.id === this.selected;
      label(c, a.name, dx, dy, selected ? "#1d1b2f" : "#f6f1e4", selected ? "#ffd84a" : "rgba(29,27,47,.82)", size);
      const bubble = !a.path.length && this.bubbles[a.id];
      if (bubble) {
        const [bx, by] = toDev(p.sx, p.sy - 36);
        bubbleAt(c, bubble, bx, by, size, dpr);
      }
    }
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
      this.canvas.title = hit && hit.agent ? this._describe(hit.agent) : hit ? hit.label : "";
    };
    this._onUp = (e) => {
      const drag = this.drag;
      this.drag = null;
      if (drag && drag.moved) return;
      const hit = this._hit(e);
      if (!hit) return;
      if (hit.agent && this.opts.onSelectAgent) this.opts.onSelectAgent(hit.agent.id);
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
      const x0 = p.sx - sp.ox;
      const y0 = p.sy - sp.oy;
      if (wx >= x0 && wx < x0 + sp.w && wy >= y0 && wy < y0 + sp.h) return { agent: a };
    }
    // tall things (boards, desks) are hit where they are drawn, not by the floor cell
    const furn = [...this.map.furniture].sort((a, b) => depthOf(b.x + b.w, b.y + b.h) - depthOf(a.x + a.w, a.y + a.h));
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

function label(c, text, x, y, fg, bg, size) {
  const w = Math.ceil(c.measureText(text).width) + Math.round(size * 0.8);
  const h = Math.round(size * 1.5);
  c.fillStyle = bg;
  c.fillRect(Math.round(x - w / 2), Math.round(y - h / 2), w, h);
  c.fillStyle = fg;
  c.fillText(text, x, y + 1);
}

function bubbleAt(c, text, x, y, size) {
  const pad = Math.round(size * 0.6);
  const w = Math.min(Math.ceil(c.measureText(text).width) + pad * 2, size * 22);
  const h = Math.round(size * 1.7);
  const bx = Math.round(x - w / 2);
  const by = Math.round(y - h);
  c.fillStyle = "#1d1b2f";
  c.fillRect(bx - 2, by - 2, w + 4, h + 4);
  c.fillStyle = "#ffffff";
  c.fillRect(bx, by, w, h);
  c.fillRect(Math.round(x - 3), by + h, 6, 4);
  c.fillStyle = "#1d1b2f";
  c.save();
  c.beginPath();
  c.rect(bx + 2, by, w - 4, h);
  c.clip();
  c.fillText(text, x, by + h / 2 + 1);
  c.restore();
}
