# Living Office Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the flat office floor with an isometric pixel-art canvas scene where agents walk between places driven by the run's events.

**Architecture:** Pure modules (art data, map, pathfinding, behaviour) compute what the office looks like and where each agent belongs from `view(state)`; a canvas scene animates agents walking between those places and handles camera and clicks. `app.js` mounts the scene in `#stage` and keeps today's flat floor behind a "2D view" toggle.

**Tech Stack:** Plain ES modules, Canvas 2D, `node --test` for the pure modules (run by `tests/test_ui_js.py`), no new dependency.

**Spec:** `docs/superpowers/specs/2026-11-29-living-office-design.md`

## Global Constraints

- No build step and no new runtime dependency; files live in `src/aicorp/ui/iso/`.
- Internal resolution about 480×270, scaled by a whole number with `image-rendering: pixelated`; isometric tiles 32×16.
- Art drawn in code from pixel maps and palettes; agents keep their portrait looks (`lookFor(seed)`, `teamSwatch(team, protected)` from `sprites.js`).
- 30 fps cap; the loop stops when nothing moves and when `document.hidden`.
- `prefers-reduced-motion: reduce`: no walking (agents appear at their place), no idle animation.
- The backend, the event log and `state.js` are not changed.
- Every state has a visible icon or tag, not only an animation.
- No commits: the owner has not asked for them (work stays on branch `ui/new-run-panel`).

## Review Focus

1. **Reload or replay scrub mid-run:** agents must stand where the log says (desk, meeting seat, break room, gone), never mid-walk from a stale spot. Test: `placeOf` is a pure function of the view (Task 4) and the scene's `update(..., {jump: true})` snaps (Task 5).
2. **An agent name in a meeting's `participant_names` that matches no agent, or two agents with one name:** must not crash and must not seat a stranger. Test in Task 4.
3. **A company that grows past the planned seats (20+ agents, many teams):** every agent still gets a desk and a walkable path. Test in Task 2 (25 agents, 6 teams).
4. **No path between two cells** (furniture blocks, or an agent standing on a blocked cell after a re-layout): the agent must teleport to its place, not freeze or throw. Test in Task 3 (`findPath` returns null) and Task 5 (fallback).
5. **The canvas cannot be created or throws while drawing:** the page falls back to the flat floor instead of showing nothing. Covered in Task 6.

---

### Task 1: Art data (tiles, furniture, characters)

**Files:**
- Create: `src/aicorp/ui/iso/art.js`
- Test: `tests/ui/iso_art.test.mjs`

**Interfaces:**
- Produces: `type Sprite = {w: number, h: number, ox: number, oy: number, px: Uint8Array, palette: string[]}` (`px[y*w+x]` indexes `palette`; 0 is transparent; `ox, oy` = anchor at the sprite's feet/base).
- Produces: `tileSprite(kind: "floor"|"carpet"|"wood"|"tile", variant: number): Sprite`, `wallSprite(side: "left"|"right", kind: "plain"|"window"|"door"): Sprite`, `furnitureSprite(kind: FurnitureKind, opts?: object): Sprite` with `FurnitureKind` in `desk, ceo_desk, chair, meeting_table, sofa, coffee, plant, rack, kanban, memo_board, clock, door_frame, light`.
- Produces: `characterFrames(seed: string, shirt: string): {[pose: "stand"|"walk"|"sit"|"type"]: {[dir: "ne"|"nw"|"se"|"sw"]: Sprite[]}}` (walk has 4 frames, type 2, stand 2 for breathing, sit 1).
- Produces: `iconSprite(kind: "working"|"blocked"|"meeting"|"idle"|"memo"|"pass"|"fail"|"alarm"): Sprite`.

- [ ] **Step 1: Write the failing tests** in `tests/ui/iso_art.test.mjs`: `every sprite's px.length === w*h and every index < palette.length`; `characterFrames("ada", "#3d6ee6").walk.se.length === 4`; `characterFrames is deterministic (same seed → identical px)`; `different seeds give different hair or skin palette entries`; `palette[0] === "transparent"` for every sprite.
- [ ] **Step 2: Run** `node --test tests/ui/iso_art.test.mjs`. Expected: FAIL, module not found.
- [ ] **Step 3: Implement** `art.js`: pixel maps as string rows (`".": 0`, letters map to palette slots), compiled once and cached by key; colours from `lookFor(seed)` and the shirt colour; the 4 directions come from 2 drawn facings plus horizontal mirroring.
- [ ] **Step 4: Run** the test. Expected: PASS.

### Task 2: Office map from the org

**Files:**
- Create: `src/aicorp/ui/iso/map.js`
- Test: `tests/ui/iso_map.test.mjs`

**Interfaces:**
- Consumes: `seatingPlan(agents)` from `office.js`.
- Produces: `type Cell = {x: number, y: number}`; `type Seat = Cell & {facing: "ne"|"nw"|"se"|"sw"}`.
- Produces: `buildMap(agents: Record<string, AgentView>): OfficeMap` where `OfficeMap = {cols, rows, floor: string[][] /* tile kind per cell */, walls: {cell: Cell, side, kind}[], furniture: {kind, cell: Cell, w: number, h: number, id?: string}[], blocked: boolean[][], areas: {id, label, x, y, w, h}[], desks: Record<agentId, Seat>, meetingSeats: Seat[], breakSpots: Seat[], entrance: Cell, exit: Cell, ownerSeat: Seat, hotspots: {kind: "memo_board"|"meeting"|"owner"|"kanban", x, y, w, h}[]}`.
- Produces: `layoutKey(agents): string` (changes only when the set of agents, teams or protected flags changes, so the map is rebuilt only then).

- [ ] **Step 1: Write the failing tests**: `every agent gets a desk, retired ones too (they leave from it)`; `protected agents (tester, hr) sit in the "independent" area`; `the CEO (role "ceo") sits in the "ceo" area`; `25 agents across 6 teams: every desk cell is in bounds, not blocked, and distinct`; `every desk, meeting seat, break spot and the entrance is reachable from the entrance` (flood fill over `!blocked`); `buildMap is deterministic for the same agents`; `layoutKey ignores spend and activity changes`; `the map is at most 40×40 cells for 25 agents`.
- [ ] **Step 2: Run** `node --test tests/ui/iso_map.test.mjs`. Expected: FAIL.
- [ ] **Step 3: Implement** `buildMap`: fixed rooms (entrance, CEO office with the owner seat, meeting room with 8 seats, independent room, break room with 6 spots, server corner with the rack, wall hotspots for kanban and memo board), then team areas packed in a row of 3-column desk blocks that grows downward; the area sizes come from the team's headcount. Desks block their cell; each seat is the walkable cell in front of its desk.
- [ ] **Step 4: Run** the test. Expected: PASS.

### Task 3: Pathfinding and isometric geometry

**Files:**
- Create: `src/aicorp/ui/iso/path.js`, `src/aicorp/ui/iso/geom.js`
- Test: `tests/ui/iso_path.test.mjs`

**Interfaces:**
- Produces: `findPath(blocked: boolean[][], from: Cell, to: Cell): Cell[] | null` (A*, 4-neighbour, path includes both ends; seats are never blocked cells, so a blocked `to` or an unreachable one returns null).
- Produces: `toScreen(cell: {x, y}, tile = {w: 32, h: 16}): {sx, sy}`, `toCell(sx, sy, tile): {x, y}` (inverse, floored), `facingOf(from: Cell, to: Cell): "ne"|"nw"|"se"|"sw"`, `depthOf(x, y, z = 0): number`.

- [ ] **Step 1: Write the failing tests**: `straight path length equals manhattan distance + 1`; `goes around a wall of blocked cells`; `returns null when the target is walled in`; `returns [from] when from equals to`; `toCell(toScreen(c)) round-trips for 100 cells`; `facingOf` for each of the 4 neighbour steps; `depthOf orders (2,3) after (1,3) and (2,2)`.
- [ ] **Step 2: Run** `node --test tests/ui/iso_path.test.mjs`. Expected: FAIL.
- [ ] **Step 3: Implement** both files (binary-heap or simple sorted open list; maps are at most 40×40).
- [ ] **Step 4: Run** the test. Expected: PASS.

### Task 4: Behaviour: where each agent belongs, and errands

**Files:**
- Create: `src/aicorp/ui/iso/behaviour.js`
- Test: `tests/ui/iso_behaviour.test.mjs`

**Interfaces:**
- Consumes: `view(state)` shape (agents with `activity` in `working|idle|blocked|retired`, `status`, `name`, `role`, `protected`; `meetings[].open`, `participant_names`; `memos[]`; `killed`, `verdict`, `pending`), `focusMeeting` from `office.js`, `OfficeMap` from Task 2.
- Produces: `placeOf(agent, v, map): Place` where `Place = {where: "desk"|"meeting"|"break"|"gone", seat: Seat | null, pose: "sit"|"type"|"stand", icon: IconKind | null}`.
- Produces: `errandsBetween(prev: View | null, next: View): Errand[]` where `Errand = {agentId, kind: "memo"|"collect", toAgentId?: string}`: memos sent with `seq > prev.last_seq` become `memo` errands (sender walks to recipient's desk); the tester becoming `working` becomes a `collect` errand to the busiest team's area. Returns `[]` when `prev` is null (reload) or `next.last_seq < prev.last_seq` (scrub back).
- Produces: `bubblesOf(v): Record<agentId, string>` (meeting lines from the open meeting's last round, else the latest memo subject within `recentBubbles`).

- [ ] **Step 1: Write the failing tests** (rules in the spec's event table): `retired → where "gone"`; `working → desk, pose "type", icon "working"`; `blocked → desk, pose "sit", icon "blocked"`; `idle → break spot, stable for the same agent id`; `open meeting with the agent's name → meeting seat, icon "meeting", even if idle`; `closed meeting → back at desk`; `killed (run not yet ended) → same where and seat as without the kill, pose "stand", icon "alarm"` (the scene freezes walks); `run ended (finished) → everyone at desk, idle icon`; `participant name matching no agent seats nobody`; `two agents with the same name in a meeting: both seated, no seat used twice`; `errandsBetween(null, v) is []`; `a new memo gives one memo errand from sender to recipient`; `scrubbing back gives []`; `placeOf is the same for a view folded from events in one go and folded incrementally`.
- [ ] **Step 2: Run** `node --test tests/ui/iso_behaviour.test.mjs`. Expected: FAIL.
- [ ] **Step 3: Implement** `behaviour.js` (pure; break spots assigned by `hashStr(agent.id)` from `sprites.js`, collisions resolved by the next free spot in id order).
- [ ] **Step 4: Run** the test. Expected: PASS.

### Task 5: The canvas scene

**Files:**
- Create: `src/aicorp/ui/iso/scene.js`

**Interfaces:**
- Consumes: Tasks 1-4.
- Produces: `class OfficeScene { constructor(canvas: HTMLCanvasElement, opts: {onSelectAgent(id), onHotspot(kind), reducedMotion: boolean}); update(v: View, opts: {jump: boolean, speed?: number}): void; setSelected(id: string | null): void; follow(id: string | null): void; resize(): void; destroy(): void }`.

- [ ] **Step 1: Implement** the scene: rebuild the map when `layoutKey` changes; per agent an actor `{cell, path, frame, pose, dir}`; on `update` compute `placeOf` for each agent, start a path walk to a changed place (or snap when `jump`, reduced motion, or `findPath` is null), queue errands from `errandsBetween` (walk there, show the memo icon, walk back); new hires start at `map.entrance`, `gone` agents walk to `map.exit` then disappear. Draw back to front by `depthOf`: floor, walls, furniture and actors interleaved, then name tags, icons and bubbles at full resolution on top. Camera: integer zoom 2-4 that fits the map by default, drag to pan, wheel to zoom, follow mode. Hit-testing: actors first (sprite bounds), then `hotspots`. Loop with `requestAnimationFrame`, 30 fps cap, stops when no actor moves and no bubble is fading, and on `visibilitychange` hidden. Kill: a red tint overlay pulses while `v.killed` and the run is not ended. Walk speed 4 cells per second, times `speed` in replay.
- [ ] **Step 2: Verify in the browser** with `uv run aicorp serve --fake` and a todo run: agents walk in from the entrance after approval, type at their desks, walk to the meeting room on `meeting.started`, return on the decision, drift to the break room when idle; a memo makes the sender walk to the recipient. Screenshot it and look at it.
- [ ] **Step 3: Verify the frame time** with the shortener demo (`--demo shortener`, which hires sub-agents): the browser performance panel shows frames under 33 ms; the loop is idle (no rAF callbacks) a few seconds after the run ends.

### Task 6: Mount it in the office, 2D toggle and accessibility

**Files:**
- Modify: `src/aicorp/ui/index.html` (a `<canvas id="iso">` in `#stage`, a "2D view / 3D view" toggle button in the toolbar, an off-screen `<ul id="floor-a11y">`)
- Modify: `src/aicorp/ui/app.js` (`renderStage` calls `scene.update`; the replay scrubber passes `jump: true` and the replay speed; `selectAgent` calls `scene.setSelected`; hotspots map to `selectTab("memos")`, `selectTab("meeting")`, `openActionItem()`, `selectTab("activity")`)
- Modify: `src/aicorp/ui/styles.css`

**Interfaces:**
- Consumes: `OfficeScene` from Task 5.

- [ ] **Step 1: Implement** the mount: create the scene in a `try`; on any error (no 2D context, a draw exception caught once in the loop) log it, set `localStorage["aicorp.floor"]="2d"` for this session only (sessionStorage), and render the flat floor. The toggle saves the choice in `localStorage` (wrapped in try/catch) and switches between `#floor` and `#iso`. `#floor-a11y` lists each agent as "name, role: status (where)" and updates with every render; arrow keys and 1-9 keep selecting agents.
- [ ] **Step 2: Verify** in the browser: click an agent (selected outline, team panel highlights), click the memo board (Memos opens), the meeting room (Meeting opens), the owner seat (action item opens); press 2D view and back; reload keeps the choice; with the DevTools "prefers-reduced-motion: reduce" emulation, agents appear at their places without walking; replay a finished run and scrub back and forth: nobody walks backwards.
- [ ] **Step 3: Run** `uv run pytest -q tests/test_ui_js.py` (all node UI tests, including the four new files). Expected: PASS.

### Task 7: Docs and the full suite

**Files:**
- Modify: `CHANGELOG.md` (Unreleased: Added), `docs/GUIDE.md` (the office section: what agents doing what looks like, the 2D toggle)

- [ ] **Step 1: Write** the CHANGELOG entry and the guide paragraph.
- [ ] **Step 2: Run** the full suite in the background: `uv run pytest -q -p no:cacheprovider`. Expected: no failures beyond those already known before this work.
