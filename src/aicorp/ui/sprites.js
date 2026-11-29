// Original pixel art for the office, drawn in code as SVG rects (no image files).
// Pure: every function returns an SVG/HTML string. One logical pixel = one SVG unit; the
// CSS scales every sprite by the integer --s (see styles.css), so edges stay crisp.
//
// Palette keys used in the maps:
//   k outline ink   h hair   s skin   S skin shade   e eye   t shirt   T shirt shade
//   C cap (shirt shade)   . transparent

export const SKIN = ["#f4d0a8", "#dba375", "#a86a40", "#6f4229"];
export const SKIN_SHADE = ["#d9ab80", "#b9814f", "#87512d", "#52301c"];
export const HAIR = ["#2b1d1a", "#5c3421", "#c08a2c", "#9c3a2b", "#cfcbd8", "#3b3f78"];
const STYLES = ["short", "long", "bun", "cap"];

/** Shirt + rug colours per team. Leadership is fixed; other teams take a slot by name. */
export const TEAM_SWATCHES = [
  { shirt: "#2c7d99", rug: "#5b9db3", rugEdge: "#2c6378" }, // teal
  { shirt: "#b2533f", rug: "#c98a67", rugEdge: "#8a4a33" }, // terracotta
  { shirt: "#5d8a2e", rug: "#93b55e", rugEdge: "#56762d" }, // moss
  { shirt: "#b8871b", rug: "#d6b45c", rugEdge: "#937024" }, // mustard
  { shirt: "#2f8f7f", rug: "#6fb7a4", rugEdge: "#2f7464" }, // sea green
];
export const LEADERSHIP = { shirt: "#8f2f45", rug: "#b2465a", rugEdge: "#74253a" };
export const PROTECTED = { shirt: "#6a4bab", rug: "#b4a1dc", rugEdge: "#6a4bab" };
export const OWNER = { shirt: "#3d6ee6", rug: "#7d9cf0", rugEdge: "#2f56b8" };

/** FNV-1a 32-bit hash of a string (stable look per agent). */
export function hashStr(s) {
  let h = 0x811c9dc5;
  for (const ch of String(s)) {
    h ^= ch.codePointAt(0);
    h = Math.imul(h, 0x01000193) >>> 0;
  }
  return h >>> 0;
}

/** Deterministic look for an agent id/name: skin, hair colour and hair style indexes. */
export function lookFor(seed) {
  const h = hashStr(seed);
  return { skin: h % SKIN.length, hair: (h >>> 4) % HAIR.length, style: STYLES[(h >>> 9) % STYLES.length], delay: (h >>> 13) % 40 / 10 };
}

/** The swatch for a team ("leadership" and protected agents have their own). */
export function teamSwatch(team, isProtected = false) {
  if (isProtected) return PROTECTED;
  if (team === "leadership") return LEADERSHIP;
  return TEAM_SWATCHES[hashStr(team || "unassigned") % TEAM_SWATCHES.length];
}

// ------------------------------------------------------------------ map -> rects

/** Turn a pixel map (array of equal-length strings) into <rect>s, merging horizontal runs. */
export function mapRects(rows, colors, ox = 0, oy = 0) {
  let out = "";
  rows.forEach((row, y) => {
    let x = 0;
    while (x < row.length) {
      const c = row[x];
      if (c === "." || !colors[c]) { x++; continue; }
      let w = 1;
      while (row[x + w] === c) w++;
      out += `<rect x="${ox + x}" y="${oy + y}" width="${w}" height="1" fill="${colors[c]}"/>`;
      x += w;
    }
  });
  return out;
}

const r = (x, y, w, h, fill) => `<rect x="${x}" y="${y}" width="${w}" height="${h}" fill="${fill}"/>`;
/** Outlined box: 1px ink frame around a filled body. */
const box = (x, y, w, h, fill, ink = "var(--px-ink)") => r(x, y, w, h, ink) + r(x + 1, y + 1, w - 2, h - 2, fill);

const svg = (w, h, body, cls = "", extra = "") =>
  `<svg class="px ${cls}" viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" style="--w:${w};--h:${h}" shape-rendering="crispEdges" aria-hidden="true" focusable="false"${extra}>${body}</svg>`;

// ------------------------------------------------------------------ people

const HEADS = {
  short: [
    "...kkkkkk...",
    "..khhhhhhk..",
    ".khhhhhhhhk.",
    ".khhsshhhhk.",
    ".kssssssssk.",
  ],
  long: [
    "...kkkkkk...",
    "..khhhhhhk..",
    ".khhhhhhhhk.",
    "khhhsshhhhhk",
    "khsssssssshk",
  ],
  bun: [
    "...kkkkkk...",
    "..khhhhhhk..",
    ".khhhhhhhhk.",
    ".khsssshhhk.",
    ".kssssssssk.",
  ],
  cap: [
    "...kkkkkk...",
    "..kCCCCCCk..",
    ".kCCCCCCCCk.",
    ".kkkkkkkkkkk",
    ".kssssssssk.",
  ],
};
const FACE = {
  open: ".kssessessk.",
  shut: ".kssSssSssk.",
};
const BODY = [
  ".kssssssssk.",
  "..kssSSssk..",
  "...kkSSkk...",
  ".kkttSSttkk.",
  "kttttttttttk",
  "ktTttttttTtk",
  "ktTttttttTtk",
];
const LONG_BODY = [
  "khsssssssshk",
  "khkssSSsskhk",
  "khhkkSSkkhhk",
  ".kkttSSttkk.",
  "kttttttttttk",
  "ktTttttttTtk",
  "ktTttttttTtk",
];

function colorsFor(look, shirt) {
  return {
    k: "var(--px-ink)", h: HAIR[look.hair], s: SKIN[look.skin], S: SKIN_SHADE[look.skin],
    e: "var(--px-ink)", t: shirt, T: "rgba(0,0,0,.22)", C: shirt,
  };
}

/** Seated person, upper body, 12x12, at (ox, oy). Eyes blink via the .blink group. */
function personRects(look, shirt, ox, oy) {
  const c = colorsFor(look, shirt);
  const long = look.style === "long";
  const head = HEADS[look.style] || HEADS.short;
  const faceRow = long ? "khssessesshk" : FACE.open;
  const shutRow = long ? "khssSssSsshk" : FACE.shut;
  const body = long ? LONG_BODY : BODY;
  let out = mapRects(head, c, ox, oy);
  out += mapRects([faceRow], c, ox, oy + 5);
  out += mapRects(body, c, ox, oy + 6);
  if (look.style === "bun") out += mapRects(["..kkk", ".khhhk", ".khhhk"], c, ox + 7, oy - 3);
  out += `<g class="blink">${mapRects([shutRow], c, ox, oy + 5)}</g>`;
  return out;
}

/** A small standalone head-and-shoulders portrait (team list, org chart): 12x13. */
export function portraitSvg(seed, shirt, cls = "") {
  const look = lookFor(seed);
  return svg(12, 13, personRects(look, shirt, 0, 0).replace(/<g class="blink">.*?<\/g>/, ""), `portrait ${cls}`);
}

// ------------------------------------------------------------------ desks

const SCREENS = {
  working: { bg: "#123524", ink: "#7be3a0" },
  idle: { bg: "#1c2546", ink: "#93a6e0" },
  blocked: { bg: "#52121c", ink: "#ff7a7a" },
  retired: { bg: "#2b2a38", ink: "#3d3b50" },
  owner: { bg: "#13245c", ink: "#9db8ff" },
  meeting: { bg: "#1c2546", ink: "#93a6e0" },
};

function screenRects(state, x, y) {
  // screen area: 12 x 7 at (x, y)
  const sc = SCREENS[state] || SCREENS.idle;
  let out = r(x, y, 12, 7, sc.bg);
  if (state === "working" || state === "owner") {
    out += `<g class="fa">${r(x + 1, y + 1, 6, 1, sc.ink)}${r(x + 1, y + 3, 9, 1, sc.ink)}${r(x + 3, y + 5, 5, 1, sc.ink)}</g>`;
    out += `<g class="fb">${r(x + 1, y + 1, 9, 1, sc.ink)}${r(x + 3, y + 3, 4, 1, sc.ink)}${r(x + 1, y + 5, 7, 1, sc.ink)}${r(x + 9, y + 5, 1, 1, "#ffffff")}</g>`;
  } else if (state === "blocked") {
    out += r(x + 5, y + 1, 2, 3, sc.ink) + r(x + 5, y + 5, 2, 1, sc.ink);
  } else if (state === "idle" || state === "meeting") {
    out += `<g class="fa">${r(x + 3, y + 2, 1, 1, sc.ink)}</g><g class="fb">${r(x + 8, y + 4, 1, 1, sc.ink)}</g>`;
  } else {
    out += r(x + 1, y + 1, 2, 1, sc.ink) + r(x + 1, y + 2, 1, 1, sc.ink);
  }
  return out;
}

function badgeRects(kind, x, y) {
  // 7x7 floating badge: "!" (blocked, amber) or "?" (owner needed, cobalt)
  const fill = kind === "blocked" ? "var(--blocked)" : "var(--owner)";
  const ink = kind === "blocked" ? "var(--px-ink)" : "#ffffff";
  let out = box(x, y, 7, 7, fill);
  if (kind === "blocked") out += r(x + 3, y + 1, 1, 3, ink) + r(x + 3, y + 5, 1, 1, ink);
  else out += r(x + 2, y + 1, 3, 1, ink) + r(x + 4, y + 2, 1, 1, ink) + r(x + 3, y + 3, 1, 1, ink) + r(x + 3, y + 5, 1, 1, ink);
  return `<g class="badge">${out}</g>`;
}

/**
 * One workstation, 40x34, 3/4 top-down view: chair, seated person, desk with monitor.
 * state: working | idle | blocked | retired | meeting (desk empty, person is in the lounge)
 * opts: {seed, shirt, owner, waiting, delay, lamp ("pass"|"fail"|"run")}
 */
export function workstationSvg(state, opts = {}) {
  const look = lookFor(opts.seed || "x");
  const shirt = opts.shirt || "#777";
  const W = 40, H = 34;
  let b = "";
  // chair
  const chair = "var(--chair)";
  if (state === "retired" || state === "meeting") {
    b += box(13, 10, 12, 12, chair) + r(15, 12, 8, 1, "rgba(255,255,255,.18)");
  } else {
    b += box(7, 12, 14, 10, chair);
    b += personRects(look, shirt, 8, 9);
  }
  // desk: top surface + front face
  b += box(1, 21, 38, 4, "var(--oak)") + box(1, 24, 38, 9, "var(--oak-dark)");
  b += r(4, 27, 9, 1, "var(--px-ink)") + r(27, 27, 9, 1, "var(--px-ink)"); // drawer lines
  b += r(8, 29, 3, 1, "var(--oak)") + r(31, 29, 3, 1, "var(--oak)");
  // keyboard + hands
  if (state !== "retired") {
    b += box(9, 21, 10, 3, "#e6e1d4") + r(10, 22, 1, 1, "#9b968a") + r(12, 22, 1, 1, "#9b968a") + r(14, 22, 1, 1, "#9b968a") + r(16, 22, 1, 1, "#9b968a");
  }
  if (state === "working") {
    const skin = SKIN[look.skin];
    b += `<g class="fa">${r(9, 21, 2, 1, skin)}${r(17, 22, 2, 1, skin)}</g><g class="fb">${r(9, 22, 2, 1, skin)}${r(17, 21, 2, 1, skin)}</g>`;
  } else if (state === "idle" || state === "blocked") {
    const skin = SKIN[look.skin];
    b += r(9, 22, 2, 1, skin) + r(17, 22, 2, 1, skin);
  }
  // monitor(s)
  const scr = opts.owner ? "owner" : state;
  b += box(23, 9, 14, 10, "var(--metal)") + screenRects(scr, 24, 10) + r(29, 19, 3, 2, "var(--px-ink)");
  // mug (with steam when idle) or a packed box when retired
  if (state === "retired") {
    b += box(4, 14, 14, 8, "#c4935a") + r(10, 14, 2, 8, "#e7cf9f") + r(5, 17, 12, 1, "rgba(0,0,0,.18)");
  } else {
    b += box(2, 17, 4, 5, "#e9e4d8") + r(6, 18, 1, 2, "var(--px-ink)");
    if (state === "idle") b += `<g class="fa">${r(3, 14, 1, 2, "#ffffff")}</g><g class="fb">${r(4, 13, 1, 2, "#ffffff")}</g>`;
  }
  // verdict lamp on the tester's desk
  if (opts.lamp) {
    const lampColor = { pass: "var(--working)", fail: "var(--kill)", run: "var(--blocked)" }[opts.lamp] || "var(--metal)";
    b += box(36, 15, 4, 6, "var(--metal)") + r(37, 16, 2, 2, lampColor);
  }
  if (state === "blocked") b += badgeRects("blocked", 20, 1);
  if (opts.waiting) b += badgeRects("owner", 20, 1);
  return svg(W, H, b, `ws ws-${state}`, opts.delay !== undefined ? ` data-d="${opts.delay}"` : "");
}

/** The CEO's big desk: two monitors on a wide desk, 56x34. */
export function ceoDeskSvg(state, opts = {}) {
  const look = lookFor(opts.seed || "ceo");
  const W = 56, H = 34;
  let b = "";
  if (state === "retired" || state === "meeting") b += box(21, 10, 14, 12, "var(--chair)");
  else b += box(20, 11, 16, 11, "var(--chair)") + personRects(look, opts.shirt || LEADERSHIP.shirt, 22, 9);
  b += box(1, 21, 54, 4, "var(--oak)") + box(1, 24, 54, 9, "var(--oak-dark)") + r(18, 27, 20, 1, "var(--px-ink)");
  b += box(3, 9, 14, 10, "var(--metal)") + screenRects(state === "working" ? "working" : state, 4, 10) + r(9, 19, 3, 2, "var(--px-ink)");
  b += box(39, 9, 14, 10, "var(--metal)") + screenRects(state === "working" ? "working" : state, 40, 10) + r(45, 19, 3, 2, "var(--px-ink)");
  if (state !== "retired") b += box(23, 21, 10, 3, "#e6e1d4");
  if (state === "working") {
    const skin = SKIN[look.skin];
    b += `<g class="fa">${r(23, 21, 2, 1, skin)}${r(31, 22, 2, 1, skin)}</g><g class="fb">${r(23, 22, 2, 1, skin)}${r(31, 21, 2, 1, skin)}</g>`;
  }
  if (state === "blocked") b += badgeRects("blocked", 34, 1);
  return svg(W, H, b, `ws ws-${state}`, opts.delay !== undefined ? ` data-d="${opts.delay}"` : "");
}

// ------------------------------------------------------------------ lounge

/** Bean bag with an optional seated person: 16x18. */
export function beanBagSvg(color, person) {
  let b = "";
  if (person) b += personRects(lookFor(person.seed), person.shirt, 2, 0);
  b += `<rect x="1" y="11" width="14" height="6" fill="var(--px-ink)"/><rect x="0" y="12" width="16" height="4" fill="var(--px-ink)"/>`;
  b += r(1, 12, 14, 4, color) + r(2, 11, 12, 1, color) + r(2, 12, 6, 1, "rgba(255,255,255,.3)");
  return svg(16, 18, b, "bean");
}

/** Round rug (pixel ellipse) of w x h with a ring. */
export function roundRugSvg(w, h, fill, ring) {
  let b = "";
  const cx = w / 2, cy = h / 2;
  for (let y = 0; y < h; y++) {
    const dy = (y + 0.5 - cy) / cy;
    const half = Math.floor(cx * Math.sqrt(Math.max(0, 1 - dy * dy)));
    if (half <= 0) continue;
    b += r(Math.round(cx - half), y, half * 2, 1, ring);
    const inner = Math.floor((cx - 3) * Math.sqrt(Math.max(0, 1 - Math.pow((y + 0.5 - cy) / (cy - 3), 2))));
    if (y >= 3 && y < h - 3 && inner > 0) b += r(Math.round(cx - inner), y, inner * 2, 1, fill);
  }
  return svg(w, h, b, "rug-round");
}

// ------------------------------------------------------------------ furniture

export function plantSvg() {
  const b = mapRects([
    "...kkkk...",
    "..kggGgk..",
    ".kgGggggk.",
    "kggggGgggk",
    "kgGgggggGk",
    ".kggGgggk.",
    "..kkggkk..",
    "...kkkk...",
    "..kppppk..",
    "..kpPppk..",
    "..kppppk..",
    "...kkkk...",
  ], { k: "var(--px-ink)", g: "#3f9a4b", G: "#6cc46f", p: "#b5603c", P: "#d9845a" });
  return svg(10, 12, b, "plant");
}

export function clockSvg() {
  const b = mapRects([
    "..kkkk..",
    ".kwwwwk.",
    "kwwkwwwk",
    "kwwkwwwk",
    "kwwkkkwk",
    "kwwwwwwk",
    ".kwwwwk.",
    "..kkkk..",
  ], { k: "var(--px-ink)", w: "#f6f1e4" });
  return svg(8, 8, b, "clock");
}

export function windowSvg() {
  let b = box(0, 0, 40, 22, "#8fc8ef") + r(1, 1, 38, 1, "#ffffff");
  b += r(6, 6, 8, 2, "#ffffff") + r(4, 8, 12, 2, "#ffffff") + r(24, 12, 10, 2, "#ffffff") + r(26, 10, 5, 2, "#ffffff");
  b += r(19, 1, 2, 20, "var(--px-ink)") + r(1, 10, 38, 1, "var(--px-ink)");
  b += r(0, 22, 40, 2, "var(--metal)");
  return svg(40, 24, b, "window");
}

export function shelfSvg() {
  const books = ["#c0392b", "#e2b13c", "#3d6ee6", "#2f8f7f", "#8e44ad", "#e67e22", "#5d8a2e"];
  let b = box(0, 0, 22, 30, "var(--oak-dark)");
  for (let row = 0; row < 3; row++) {
    const y = 2 + row * 9;
    let x = 2;
    for (let i = 0; x < 19; i++) {
      const w = 2 + ((row * 3 + i) % 2);
      const h = 6 - ((row + i) % 3 === 0 ? 1 : 0);
      b += r(x, y + (7 - h), w, h, books[(row * 2 + i) % books.length]);
      x += w + (i % 3 === 2 ? 1 : 0);
    }
    b += r(1, y + 7, 20, 1, "var(--px-ink)");
  }
  return svg(22, 30, b, "shelf");
}

export function kitchenSvg() {
  let b = "";
  b += box(0, 0, 14, 34, "#e9eef2") + r(1, 12, 12, 1, "var(--px-ink)") + r(11, 4, 1, 4, "var(--metal)") + r(11, 16, 1, 6, "var(--metal)"); // fridge
  b += box(14, 14, 34, 20, "var(--oak)") + r(15, 15, 32, 2, "#d9cfb8"); // counter
  b += box(18, 4, 9, 11, "#3a3d52") + r(20, 6, 5, 2, "#e14b4b") + r(21, 11, 3, 3, "#e9e4d8"); // coffee machine
  b += `<g class="fa">${r(22, 1, 1, 2, "#ffffff")}</g><g class="fb">${r(23, 0, 1, 2, "#ffffff")}</g>`;
  b += box(32, 9, 12, 6, "#f6f1e4") + r(34, 11, 8, 2, "#d7303a"); // fruit bowl-ish tray
  // V7 polish: a water cooler and a little round table with two stools and mugs
  b += box(50, 8, 8, 26, "#dfe9f3") + r(51, 3, 6, 6, "#8fc7ee") + r(52, 4, 4, 3, "#cfe9fb") + r(53, 16, 2, 2, "#2c7d99");
  b += r(66, 22, 16, 2, "var(--oak-dark)") + r(73, 24, 2, 8, "var(--oak-dark)") + r(70, 31, 8, 2, "var(--oak-dark)");
  b += r(68, 20, 3, 2, "#e9e4d8") + r(77, 20, 3, 2, "#e9e4d8") + r(69, 19, 1, 1, "#7a4a2a") + r(78, 19, 1, 1, "#7a4a2a");
  b += box(62, 26, 4, 3, "#d7303a") + r(63, 29, 2, 5, "var(--metal)") + box(82, 26, 4, 3, "#2c7d99") + r(83, 29, 2, 5, "var(--metal)");
  b += `<g class="fa">${r(69, 17, 1, 2, "#ffffff")}</g><g class="fb">${r(70, 16, 1, 2, "#ffffff")}</g>`;
  return svg(90, 34, b, "kitchen");
}

/** Server rack: one LED row per sandbox slot; `running` slots glow. */
export function rackSvg(running, slots = 4) {
  let b = box(0, 0, 22, 40, "#2e3047");
  for (let i = 0; i < slots; i++) {
    const y = 3 + i * 9;
    const on = i < running;
    b += box(2, y, 18, 7, "#44475f") + r(4, y + 3, 9, 1, "#5d6079");
    b += on
      ? `<g class="fa">${r(15, y + 2, 2, 2, "#5be38d")}</g><g class="fb">${r(15, y + 2, 2, 2, "#2f9a5a")}</g>`
      : r(15, y + 2, 2, 2, "#5d6079");
  }
  return svg(22, 40, b, "rack");
}

/** Home page building: the AI Corporation tower with lit windows. */
export function buildingSvg(seed = "aicorp") {
  const h = hashStr(seed);
  let b = box(10, 6, 60, 74, "#3c4266") + r(11, 7, 58, 3, "#4e557f");
  b += box(30, 0, 20, 8, "#3c4266");
  let i = 0;
  for (let y = 14; y < 66; y += 9) {
    for (let x = 16; x < 64; x += 10) {
      const lit = ((h >>> (i % 29)) & 1) === 1 || i % 5 === 0;
      const win = lit ? "#ffd86b" : "#26283f";
      b += r(x, y, 6, 5, win);
      if (lit && i % 7 === 3) b += `<g class="fb">${r(x, y, 6, 5, "#26283f")}</g>`;
      i++;
    }
  }
  b += box(34, 66, 12, 14, "#8a5a35") + r(39, 66, 1, 14, "var(--px-ink)");
  b += r(0, 80, 80, 2, "var(--px-ink)");
  return svg(80, 82, b, "building");
}
