# Isometric office: the living office redrawn as a cosy diagonal pixel-art building

Status: built (2026-12-03), approved by the owner. Supersedes the straight-on view in 2026-11-29-living-office-design.md.

## Intent

The owner shared three reference pictures of cosy office-management scenes and picked the
first (chunky pixel art, seen at a diagonal) as the look they want. The office floor should
feel like a lively little company building you look down into: warm wood floors, desks with
chunky monitors, plants, a vending machine, a whiteboard, people chatting in speech bubbles.

This reverses the owner's 2026-11-29 decision to drop the isometric view
(docs/superpowers/specs/2026-11-29-living-office-design.md). They reversed it knowingly.

The floor is what people watch while a run works. It must keep showing, at a glance, who is
busy, who is talking to whom, who is idle and when something goes wrong.

## Goals

- A 2:1 isometric view (diamond floor tiles), drawn in pixel art on the existing canvas and
  scaled up with crisp pixels.
- A cutaway building: only the two back walls stand (with windows, a door, wall decor); the
  front edges show the floor slab's thickness, so you look into the rooms.
- Rich, warm furnishing in the style of reference 1: desks with CRT-style monitors and
  keyboards, office chairs, a CEO desk, a meeting table, sofas and a coffee table, a coffee
  machine, a vending machine, potted and tall plants, a whiteboard (the kanban), a cork
  memo board, shelves with binders, a water cooler, an aquarium, a clock, server racks.
- Chibi-proportioned characters (big head, small body) in four diagonal facings, with walk,
  sit, type and stand poses; the existing per-agent looks (skin, hair, team shirt colour)
  carry over.
- Speech bubbles in reference 1's style: white, rounded, dark outline, pixel font, a tail.
- Everything that works today keeps working, unchanged in meaning: event-driven movement
  (desk / meeting / break / errands / alarm), status icons over heads, the selection ring,
  click to select an agent, the clickable hotspots (kanban, memo board, meeting room, the
  owner's seat), follow, zoom, fit, replay jumps, the kill-switch wash.

## Non-goals

- No change to what moves people: iso/behaviour.js and iso/path.js keep their logic.
- No change to panels, the prompt bar, the side menu or any API.
- No image files: the art stays drawn in code (iso/art.js), as today.

## Anti-goals (a failure even if it works)

- Copying the referenced game's sprites, characters or exact layout. The style is the
  reference; every sprite is original.
- An office that is hard to read: people too small to tell apart, bubbles that overlap into
  noise, furniture hiding the people sitting at it.
- Slower than today, or losing anything clickable.

## Approaches

- **A. Rebuild the floor as an isometric pixel scene, still drawn in code (picked by the
  owner).** Keep the logical grid; change the projection, the art and the drawing.
- B. Keep the straight-on view and restyle the colours and furniture. Cheap, but loses the
  diagonal depth that is the point of the references.
- C. Art from image files (sprite sheets). Could look more polished only with hand-drawn
  art, which isn't available; generated-in-code art is the better bet.

## Design

**The grid stays; the projection changes.** The map is still a grid of cells (x, y) with
furniture blocking cells, seats beside desks, A* paths with four neighbours. Only how cells
reach the screen changes:

- iso/geom.js: `toScreen(cell) = ((x - y) * 16, (x + y) * 8)` for 32×16 tiles; `toCell`
  is its inverse (for clicks); `depthOf` sorts by `x + y` then z. `facingOf` returns the
  diagonal facing: +x → "se", -x → "nw", +y → "sw", -y → "ne".
- iso/map.js: the same rooms and seating rules, rearranged to be closer to square
  (today it is 40 columns wide, which in isometric is a long thin diagonal band). Proposed
  layout, back corner at the top of the screen: CEO office and meeting room along the x
  wall, independent (tester/HR) and break room along the y wall, server corner where they
  meet, team areas filling the front. Walls are the two back edges (y = -1 and x = -1),
  with the door on one of them. The "add rows to fill the screen" rule is replaced by
  scale-to-fit (below), since extra rows don't fill a rectangle in isometric.
- iso/art.js: every sprite redrawn for the diagonal view (tiles as diamonds, furniture as
  boxes showing top + two faces, the new furniture above). Characters get two drawn facings
  (front-left "sw", back-left "nw"); the other two are their mirror images. Same paletted
  Raster, same caching.
- iso/scene.js: draws floor diamonds, back walls, then furniture and people sorted by depth;
  bubbles and labels on the crisp text layer. Clicks map through the new `toCell`; people
  and tall furniture keep box hit-tests. Camera, follow, zoom and the animation loop are
  unchanged in behaviour.

**Fit.** The whole building is scaled to fit the screen (largest scale that shows it all),
centred, on a soft backdrop around the building slab. Zoom in/out and follow work as today.

**Palette (warm, like reference 1).** Honey wood floors, brown carpet in the meeting room,
grey-blue tile in the server and independent areas, cream walls with brown trim and blue
windows, green plants, red vending machine, grey CRT monitors with blue screens. Team
colours stay on shirts and on a small rug/marker per team area so teams remain readable.

## Testing

- Node tests in tests/ui: update iso_map (new layout, every desk reachable from the door,
  seats walkable), iso_art (every furniture kind and every facing builds a sprite), and add
  geom tests (`toCell(toScreen(c)) == c`, depth order, facings). iso_behaviour and iso_path
  tests should pass unchanged; that is the check that meaning didn't change.
- tests/test_ui_static.py keeps passing.
- Visual check in the real UI with the fake demo run: screenshot, look, fix.

## Left to the builder

Exact room sizes and positions, sprite pixel details, wall decor placement, backdrop colour,
how far bubbles stack before clipping, animation frame counts.
