# Isometric Office Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Redraw the living office as a cosy 2:1 isometric pixel-art building without changing what moves people.

**Architecture:** The logical grid (cells, blocked, seats, A*, behaviour) is unchanged. geom.js gets the isometric projection; map.js a squarer layout with decor; art.js isometric sprites; scene.js draws, fits and hit-tests through the new projection.

**Tech Stack:** Vanilla ES modules, Canvas 2D, `node --test tests/ui`.

**Spec:** docs/superpowers/specs/2026-12-03-isometric-office-design.md

## Global Constraints

- Tiles 32×16 (2:1). `toScreen(c)` is the cell centre: `{sx: (x - y) * 16, sy: (x + y) * 8 + 8}`.
- Grid facings stay "n" | "s" | "e" | "w" everywhere (map, behaviour, scene). On screen: e (+x) = front-right, s (+y) = front-left, w (-x) = back-left, n (-y) = back-right. art.js draws s and w; e mirrors s, n mirrors w.
- No image files; every sprite built in art.js with the Raster class.
- Walls only on the two back edges: y = -1 ("back", top-right edge) and x = -1 ("left", top-left edge, holds the door).
- iso_behaviour and iso_path tests must pass unchanged.

## Review Focus

- A company of 25 agents in 6 teams: every seat reachable, map no more than about 1.6× wider than tall in cells.
- Clicking a person standing in front of a desk selects the person, not the desk hotspot.
- A tall screen and a wide screen both show the whole building with no part cut off at fit.
- Bubbles of neighbours at adjacent desks stay readable (clipped width, one line).
- Reduced motion: still renders a single frame per update.

---

### Task 1: Isometric projection (geom.js)

**Files:** Modify `src/aicorp/ui/iso/geom.js`; Test: create `tests/ui/iso_geom.test.mjs`

**Produces:** `TILE_W = 32`, `TILE_H = 16`, `toScreen(cell) -> {sx, sy}` (cell centre), `toCell(sx, sy) -> {x, y}` (floor), `depthOf(x, y, z = 0)` ordered by `x + y` then z, `facingOf(from, to)` unchanged.

- [ ] Tests: `toCell(toScreen(c))` round-trips for cells in -2..30; `toScreen({x:1,y:0}).sx > toScreen({x:0,y:0}).sx` and both sy increase; depth of (3,4) > (4,2); facingOf unchanged cases.
- [ ] Implement; run `node --test tests/ui/iso_geom.test.mjs`.

### Task 2: Squarer floor plan with decor (map.js)

**Files:** Modify `src/aicorp/ui/iso/map.js`, `tests/ui/iso_map.test.mjs`

- COLS 28. Back band rows 0–6: CEO office x0–8 (wood), meeting room x9–18 (carpet), break room x19–27 (wood; sofa, coffee table, coffee machine, vending machine, water cooler). Corridor row 7; door at (−1, 7), entrance (0, 7). Left column from row 8: independent area x0–7 (tile), server room below it (tile, two racks). Teams from row 8 at x 9 and x 19 (2 per band, TEAM_W 9), bands growing downward. Decor: plants, shelves, aquarium in the corridor/lobby.
- `buildMap(agents)` drops the `minRows` option.
- [ ] Tests: remove the minRows test; add "the floor plan is roughly square" (`cols <= rows * 1.6` for 25 agents/6 teams; `cols <= 28`); keep the rest.
- [ ] Implement; run `node --test tests/ui/iso_map.test.mjs tests/ui/iso_behaviour.test.mjs tests/ui/iso_path.test.mjs`.

### Task 3: Isometric art (art.js)

**Files:** Modify `src/aicorp/ui/iso/art.js`, `tests/ui/iso_art.test.mjs`

**Produces:** `tileSprite(kind, variant)` (32×17 diamond, anchor its top corner), `wallSprite(side, kind)` for side "back" | "left", kind plain | window | door; `WALL_H`; `furnitureSprite(kind, opts)` anchored at the footprint's centre on the ground; `characterFrames(seed, shirt)` same shape as today; `iconSprite` unchanged. FURNITURE_KINDS adds `vending`, `cooler`, `aquarium`, `shelf`, `coffee_table`.
- Furniture sprites take the footprint: `furnitureSprite(kind, {w, h, ...opts})` so multi-cell pieces size to their cells.
- [ ] Tests: replace "walking left mirrors right" with "e mirrors s and n mirrors w"; wall test uses sides back/left; every new kind builds.
- [ ] Implement; run `node --test tests/ui/iso_art.test.mjs`.

### Task 4: Scene drawing, fit and hit-testing (scene.js)

**Files:** Modify `src/aicorp/ui/iso/scene.js`

- Draw order: backdrop, floor slab edge, floor diamonds, back walls, depth-sorted furniture and people, icons, kill wash, then the text layer (area signs on the floor, name tags, picture-1 bubbles: white, rounded, dark outline, tail).
- `_worldBounds()` from the projected corners plus wall height; `_fit()` = largest scale showing all of it, centred. Remove `minRows` and `_rowsToFill`.
- `_hit()`: people boxes first, then hotspot furniture boxes, then `toCell` on the floor.
- [ ] Run `node --test tests/ui` and `uv run --no-sync pytest tests/test_ui_static.py -q`.

### Task 5: Look and fix

- [ ] Start `uv run aicorp serve --fake`, start the demo run, screenshot in Chrome, compare with reference 1, fix what reads badly. Re-run the tests.
