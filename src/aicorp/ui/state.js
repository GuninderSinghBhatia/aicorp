// Company state derived ONLY from the event stream. FROZEN exports (Phase 0); stream S2
// implements. Rules: docs/event-stream.md. Must match aicorp.bus.replay.snapshot()
// exactly (same JSON keys and values) — an integration test compares them on
// tests/fixtures/v4_*.events.json. Pure: no DOM, no fetch, no Date.now().

export const ACTIVITY_WINDOW = 20;

/** Empty snapshot (same keys and defaults as CompanySnapshot). */
export function initialState() {
  throw new Error("not implemented");
}

/** Fold one event (wire JSON) into state. Returns the new state; must not mutate `state`
 *  in a way that breaks earlier references kept for replay scrubbing. */
export function reduce(state, event) {
  throw new Error("not implemented");
}

/** Fold a list of events from initialState(). */
export function foldAll(events) {
  throw new Error("not implemented");
}

/** A copy of state with every agent's derived `activity` filled in. */
export function view(state) {
  throw new Error("not implemented");
}
