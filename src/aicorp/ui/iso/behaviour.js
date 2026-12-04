// Where each agent belongs in the living office, and the short errands that new events
// trigger. Pure functions of view(state): a reload or a replay jump puts everyone where the
// event log says, without replaying their walks.

import { hashStr } from "../sprites.js";

const ENDED = new Set(["finished", "failed", "halted"]);
const BUBBLE_MAX = 42;

const clip = (s) => (s.length > BUBBLE_MAX ? `${s.slice(0, BUBBLE_MAX - 1)}…` : s);

/** Agent ids in each open meeting's seats: {agentId: seatIndex}. Names are matched to
 *  agents (several agents may share one name); names nobody has are skipped. */
function meetingSeating(v, seats) {
  const byName = new Map();
  for (const a of Object.values(v.agents)) {
    if (a.status === "retired") continue;
    if (!byName.has(a.name)) byName.set(a.name, []);
    byName.get(a.name).push(a.id);
  }
  const out = {};
  let next = 0;
  for (const m of v.meetings) {
    if (!m.open) continue;
    for (const name of m.participant_names) {
      for (const id of byName.get(name) || []) {
        if (id in out || next >= seats) continue;
        out[id] = next++;
      }
    }
  }
  return out;
}

/** Break spots for idle agents: each by its id's hash, collisions take the next free one. */
function breakSeating(ids, spots) {
  const out = {};
  const used = new Set();
  for (const id of [...ids].sort()) {
    if (used.size >= spots) break;
    let i = hashStr(id) % spots;
    while (used.has(i)) i = (i + 1) % spots;
    used.add(i);
    out[id] = i;
  }
  return out;
}

const deskPlace = (map, a, pose, icon) => ({ where: "desk", seat: map.desks[a.id] || null, pose, icon });

/** {agentId: Place} for the whole company. Place = {where: "desk"|"meeting"|"break"|"gone",
 *  seat, pose: "sit"|"type"|"stand", icon}. */
export function placesOf(v, map) {
  const out = {};
  const ended = ENDED.has(v.status);
  const inMeeting = ended ? {} : meetingSeating(v, map.meetingSeats.length);
  const idle = [];
  for (const a of Object.values(v.agents)) {
    // view() reads every agent as idle once the kill switch is engaged; the office freezes
    // people where they worked instead of sending them to the break room.
    const activity = v.killed && a.activity === "idle" && a.status !== "idle" && a.last_active_seq > 0
      ? "working" : a.activity;
    if (a.status === "retired") {
      out[a.id] = { where: "gone", seat: null, pose: "stand", icon: null };
    } else if (ended) {
      let icon = "idle";
      if (a.role === "tester" && v.verdict) icon = v.verdict.passed ? "pass" : "fail";
      out[a.id] = deskPlace(map, a, "sit", icon);
    } else if (a.id in inMeeting) {
      out[a.id] = { where: "meeting", seat: map.meetingSeats[inMeeting[a.id]], pose: "sit", icon: "meeting" };
    } else if (activity === "working") {
      out[a.id] = deskPlace(map, a, "type", "working");
    } else if (activity === "blocked") {
      out[a.id] = deskPlace(map, a, "sit", "blocked");
    } else if (a.status === "idle" || a.last_active_seq > 0) {
      idle.push(a.id);
    } else {
      out[a.id] = deskPlace(map, a, "sit", null); // hired, not started yet
    }
  }
  const spots = breakSeating(idle, map.breakSpots.length);
  for (const id of idle) {
    out[id] = id in spots
      ? { where: "break", seat: map.breakSpots[spots[id]], pose: "stand", icon: "idle" }
      : deskPlace(map, v.agents[id], "sit", "idle"); // more idle agents than spots
  }
  if (v.killed && !ended) {
    for (const [id, p] of Object.entries(out)) {
      if (p.where !== "gone") out[id] = { ...p, pose: "stand", icon: "alarm" };
    }
  }
  return out;
}

/** Where one agent belongs (see placesOf). */
export function placeOf(agent, v, map) {
  return placesOf(v, map)[agent.id];
}

/** Short walks triggered by new events between two views of the same run: a memo sender
 *  walks to the recipient; the tester starting work walks over to collect it. Nothing on a
 *  reload (prev null) or when the view went back in time (replay scrub). */
export function errandsBetween(prev, next) {
  if (!prev || next.last_seq <= prev.last_seq || next.run_id !== prev.run_id) return [];
  const live = (id) => next.agents[id] && next.agents[id].status !== "retired";
  const out = [];
  const seen = new Set();
  for (let i = next.memos.length - 1; i >= 0; i--) {
    const m = next.memos[i];
    if (m.seq <= prev.last_seq) break;
    if (m.from_id === m.to_id || !live(m.from_id) || !live(m.to_id) || seen.has(m.from_id)) continue;
    seen.add(m.from_id);
    out.unshift({ agentId: m.from_id, kind: "memo", toAgentId: m.to_id });
  }
  for (const t of Object.values(next.agents)) {
    if (t.role !== "tester" || t.activity !== "working") continue;
    const before = prev.agents[t.id];
    if (before && before.activity === "working") continue;
    const team = Object.values(next.agents)
      .filter((a) => !a.protected && a.role !== "ceo" && live(a.id))
      .sort((a, b) => b.last_active_seq - a.last_active_seq);
    if (team.length) out.push({ agentId: t.id, kind: "collect", toAgentId: team[0].id });
  }
  return out;
}

/** Speech bubbles: {agentId: text}. While a meeting is open, its latest round's lines;
 *  otherwise the subject of each agent's memo sent in the last few events. */
export function bubblesOf(v) {
  const out = {};
  const open = [...v.meetings].reverse().find((m) => m.open);
  if (open && open.transcript.length) {
    const round = open.transcript[open.transcript.length - 1].round;
    for (const line of open.transcript) {
      if (line.round !== round) continue;
      // Words arrive only while the owner listens in; otherwise a speaker just shows "…".
      for (const a of Object.values(v.agents)) if (a.name === line.speaker) out[a.id] = line.text ? clip(line.text) : "…";
    }
    return out;
  }
  for (const m of v.memos) {
    if (v.last_seq - m.seq <= 12 && v.agents[m.from_id]) out[m.from_id] = clip(m.subject || m.kind || "memo");
  }
  return out;
}

const IDLE_LIFE = ["coffee", "chat", "idle", "coffee", "zzz", "chat"];
const IDLE_SLOT_S = 7;

/** What an idle person in the break room is up to at scene time t (seconds): sipping
 *  coffee, chatting, dozing. Each person keeps a beat for a few seconds, offset by their
 *  id so the room never changes all at once. Pure. */
export function idleLifeIcon(id, t) {
  const h = hashStr(id);
  const slot = Math.floor((t + (h % IDLE_SLOT_S)) / IDLE_SLOT_S);
  return IDLE_LIFE[(slot + h) % IDLE_LIFE.length];
}
