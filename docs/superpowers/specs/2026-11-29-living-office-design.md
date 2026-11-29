# Living office: an isometric pixel-art floor where agents walk around

Status: built (2026-11-29). **Changed after the first build, at the owner's request:** no
diagonal (isometric) view. The office is a straight-on grid seen from a little above (the
classic handheld-RPG view: back wall across the top, furniture showing its top and front,
characters with front, back and side views), and it fills the screen: the map gets as many
rows as the screen's shape allows and is scaled to the exact fit, so nothing scrolls. Where
this document says isometric, read straight-on.

## Intent

The office floor today is a flat, top-down pixel-art board: agents sit at fixed desks and
only their status chip changes. The owner wants it to feel **alive, like a handheld
(GBA-era) pixel-art game**: an angled, isometric view with depth, chunky crisp pixels, and
agents that **physically move around** the office because of what the run is doing.

The floor is the part people watch while a run works, so the point is that the company
*looks* like a company at work: you can see who is busy, who is talking to whom, who is
idle, and when something goes wrong, without opening a panel.

## Goals

- An isometric, pixel-art office drawn on a canvas at low resolution and scaled up with
  sharp pixels.
- Agents are animated characters (idle breathing, 4-direction walk cycles, typing, sitting)
  who walk between places on paths around furniture.
- Movement and animation are driven by the run's real events (table below), so the scene is
  a faithful picture of the event log, live and in replay.
- Everything that is clickable today stays clickable: an agent or desk selects the agent;
  the memo board opens Memos; the meeting room opens Meeting; the owner's seat opens the
  pending action item.
- Names and status stay readable: a small name tag over each agent, a status icon (working,
  blocked, in meeting, idle), and the selected agent highlighted.

## Non-goals

- No player character the owner steers around. The owner has a seat ("You") and appears in
  meetings, nothing more.
- No sound, no day/night cycle, no free 3D camera rotation.
- The panels, side menu, toolbar, approval dialog, kill button, replay bar and home screen
  are not redesigned. Only the floor (`#stage`) changes.
- No change to the backend, the event log or the state reducer (`state.js`).

## Anti-goals (a failure even if it works)

- The scene contradicts the event log: a retired agent still typing, a meeting shown that
  ended, a blocked agent looking busy.
- Status that can only be read from animation. Every state also has a visible icon or tag.
- Clutter that hides who is who in a run of 10 to 20 agents.
- A laptop fan spinning: the scene must sleep when nothing moves and when the tab is hidden.
- Losing keyboard and screen-reader access that the current floor has.

## Constraints

- Plain ES modules, no build step, no new runtime dependency (the UI has none today).
- Art is drawn in code like `sprites.js` does now (pixel maps plus palettes), so there are no
  image files to manage and agents keep the looks their portraits already have
  (`lookFor(seed)`, `teamSwatch`).
- Works in current Chrome, Edge and Firefox; 30 fps or better with 20 agents on an ordinary
  laptop.
- `prefers-reduced-motion`: no walking, agents appear at their destination; idle animations
  off.

## Approaches considered

- **A. Hand-built isometric pixel engine on Canvas 2D (picked by the owner).** Our own small
  renderer, tile map, depth-sorted sprites, grid pathfinding. No dependency, true pixel art,
  closest to the handheld-game feel. Cost: all sprite and tile art drawn by us.
- B. Three.js low-poly scene rendered pixelated. Free camera, but a large dependency, heavier
  on weak machines, and reads as modern indie 3D rather than handheld pixel art.
- C. Tilt today's HTML floor with CSS and slide agents between spots. Cheapest, but no walk
  cycles or pathing: movement stays stiff, which misses "feel alive".

## Design

### Rendering

- A `<canvas>` replaces the HTML floor inside `#stage`. It draws at an internal resolution
  of about 480×270 and is scaled up by a whole number (2×, 3×, 4×) with
  `image-rendering: pixelated`, so pixels stay square. Isometric tiles are 32×16.
- Draw order is by depth (row + column, then height), so agents walk behind desks and in
  front of walls correctly.
- One animation loop (`requestAnimationFrame`, capped at 30 fps). It stops when every agent
  is still and nothing is animating, and when the tab is hidden; any event restarts it.
- Camera: the whole office fits by default; drag to pan, wheel or buttons to zoom in whole
  steps, and "follow" the selected agent. Double-click an agent to centre on it.

### The office map

Built from the run's org, like `seatingPlan` does today, and it grows as the CEO hires:

| Area | Contents |
|---|---|
| Entrance | A door or lift where new hires arrive and retirees leave |
| CEO office | CEO desk; the owner's seat ("You") next to it |
| Team areas | One area per team, a desk per agent, added as teams are hired |
| Meeting room | Round table with seats |
| Independent room | Tester and HR desks, walled off (they are outside the CEO's chain) |
| Break room | Coffee machine, sofa, plants: where idle agents go |
| Server corner | The sandbox rack, lit per running sandbox |
| Walls | Kanban board and memo board (clickable), windows, clock |

### What agents do (driven by events)

| Event | What you see |
|---|---|
| `agent.hired` | Walks in through the entrance to their desk |
| working (`llm.call`, `tool.call`) | Sits and types; screen flickers |
| `memo.sent` | Walks to the recipient's desk and hands over an envelope (or a quick envelope flight if a walk is already queued) |
| `meeting.started` | Attendees walk to the meeting room and sit; speech bubbles show `meeting.message` |
| `meeting.decision` | Everyone walks back to their desks |
| `agent.idle` | Wanders to the break room, gets coffee, sits on the sofa |
| `agent.reactivated` | Walks back to the desk |
| `test.started` / `test.verdict` | Tester walks out to collect the work, back to its room; green or red light on the verdict |
| blocked / `budget.exceeded` | Stays at the desk with a warning icon above the head |
| `agent.retired` | Walks out through the entrance and is gone |
| `killswitch.engaged` | Red alarm light, everyone freezes |
| `freeze.on` | A "hiring freeze" sign on the entrance |

Each agent has a small queue of actions (walk to, sit, type, talk, leave). A new event can
interrupt a lower-priority action (a meeting interrupts coffee). Positions are derived from
the event log, not stored, so a page reload or a jump in replay puts everyone where the log
says, without replaying every walk.

### Replay

The same behaviours play at the replay speed. Scrubbing jumps agents straight to where they
should be at that event (no walking backwards).

### Interaction and accessibility

- Click hit-testing on agents, desks, the memo board, the meeting room and the owner's seat,
  mapped to the same actions as today (`selectAgent`, `selectTab`, `openActionItem`).
- A hover tooltip with name, role and status.
- An off-screen list of agents with their status, so screen readers and keyboard users get
  what the floor showed before; arrow keys and 1–9 still select agents.
- A small "2D view" toggle that brings back today's flat floor, kept for one release as a
  fallback, and used automatically if the canvas cannot be created.

### Code layout

- `ui/iso/map.js`: the office map from the org (pure, tested).
- `ui/iso/path.js`: grid pathfinding (pure, tested).
- `ui/iso/behaviour.js`: events to per-agent action queues and positions (pure, tested).
- `ui/iso/art.js`: tiles, furniture and character sprite sheets drawn from pixel maps.
- `ui/iso/scene.js`: the canvas loop, camera, depth sorting and hit-testing.
- `app.js` swaps the floor render for the scene and keeps everything else.

### Testing

- Node tests (`tests/ui/`) for the map, the pathfinding and the event-to-behaviour logic,
  including the anti-goals: retired agents gone, meetings ending, reload equals live.
- Screenshot checks in the browser with the fake demos (todo, shortener, content) for the
  look, depth order and click targets.
- A frame-time check with a 20-agent run.

## Left to the builder

Exact palettes, tile sizes within the 32×16 grid, walk speed, the look of each piece of
furniture, the bubble style, and how areas are packed as the company grows, as long as the
goals and anti-goals above hold.
