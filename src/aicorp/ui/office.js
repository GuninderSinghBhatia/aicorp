// Pure helpers that shape a view(state) for the office UI. No DOM, no fetch.

/** Every EventType value (src/aicorp/models/events.py). EventSource only delivers named
 *  SSE events to listeners registered by name, so live.js listens to each of these.
 *  tests/ui/office.test.mjs checks this list against the Python enum. */
export const EVENT_TYPES = [
  "run.started", "run.finished", "run.failed", "run.done_declared",
  "org.proposed", "org.approved", "org.rejected", "org.template_selected",
  "agent.hired", "agent.retired", "agent.idle", "agent.reactivated", "agent.reparented",
  "memo.sent", "memo.read", "llm.call", "tool.call", "tool.denied",
  "artifact.written", "test.started", "test.prepared", "test.verdict",
  "budget.charged", "budget.warning", "budget.exceeded", "budget.allocated",
  "freeze.on", "freeze.off",
  "meeting.started", "meeting.message", "meeting.decision",
  "persona.updated", "agent.said",
  "human.interrupt", "human.reply", "killswitch.engaged",
  "hr.report", "template.saved", "eval.hidden_tests",
  "sandbox.started", "sandbox.killed", "sandbox.closed",
  "llm.fallback", "security.flagged", "tool.approval_requested", "alert.raised", "run.resumed",
  "job.queued", "job.claimed", "job.done", "org.forecast", "handbook.entry",
  "template.exported", "template.imported", "routing.applied",
  "sandbox.limit_hit", "sandbox.destroyed", "sandbox.charged",
  "repo.created", "repo.branch_created", "repo.pushed", "repo.pr_opened", "repo.merged",
  "repo.denied", "repo.token_revoked",
  "backup.pushed", "backup.failed",
  "run.mode", "stage.started", "stage.passed", "task.added", "task.assigned", "task.done",
  "task.verdict", "task.failed",

  "span.started", "span.ended",

  "workspace.changed", "workspace.handed_back",
  "workspace.delete_held", "workspace.delete_decided", "workspace.applied",
  "run.triaged", "builder.session",

  "run.factory", "task.reviewed", "task.merged", "task.conflict", "task.escalated",
  "task.spec_updated", "task.merge_requested", "task.merge_decided", "handoff", "agent.tools_set",
];

export const ENDED_STATUSES = ["finished", "failed", "halted"];

export function isEnded(status) {
  return ENDED_STATUSES.includes(status);
}

/** Display name for an actor/target id. */
export function nameOf(state, id) {
  if (id === "owner") return "You";
  if (id === "system" || id === null || id === undefined || id === "") return "System";
  const a = state.agents[id];
  return a ? a.name : "unknown";
}

/** Org chart as a forest: [{agent, children: [...]}], roots and siblings in hire order.
 *  An agent whose parent_id is null or unknown is a root. */
export function buildOrgTree(agents) {
  const list = Object.values(agents);
  const nodes = new Map(list.map((a) => [a.id, { agent: a, children: [] }]));
  const roots = [];
  for (const a of list) {
    const parent = a.parent_id && a.parent_id !== a.id ? nodes.get(a.parent_id) : undefined;
    if (parent) parent.children.push(nodes.get(a.id));
    else roots.push(nodes.get(a.id));
  }
  return roots;
}

/** Seats for the floor plan. Protected agents (independent tester, HR) sit in a separate
 *  annex; everyone else sits in a room per team, rooms in order of first hire, except the
 *  CEO's team ("leadership"), which always comes first because the owner sits there. */
export function seatingPlan(agents) {
  const rooms = new Map();
  const annex = [];
  for (const a of Object.values(agents)) {
    if (a.protected) {
      annex.push(a);
      continue;
    }
    const team = a.team || "unassigned";
    if (!rooms.has(team)) rooms.set(team, []);
    rooms.get(team).push(a);
  }
  const teams = [...rooms.entries()].map(([team, members]) => ({ team, agents: members }));
  teams.sort((x, y) => (y.team === "leadership") - (x.team === "leadership"));
  return { teams, annex };
}

/** Latest memo each sender sent within the last `window` seqs: {from_id: memo}. Drives the
 *  speech bubbles over desks. */
export function recentBubbles(state, window = 12) {
  const out = {};
  for (const m of state.memos) {
    if (state.last_seq - m.seq <= window) out[m.from_id] = m;
  }
  return out;
}

/** The meeting the owner should see: the one the pending seat is for, else the newest open
 *  one, else the newest meeting (closed), else null. */
export function focusMeeting(state) {
  const ms = state.meetings;
  if (!ms.length) return null;
  const pend = state.pending;
  if (pend && pend.kind === "meeting" && pend.payload && pend.payload.meeting_id) {
    const m = ms.find((x) => x.id === pend.payload.meeting_id);
    if (m) return m;
  }
  for (let i = ms.length - 1; i >= 0; i--) if (ms[i].open) return ms[i];
  return ms[ms.length - 1];
}

/** Meeting lines with seq > afterSeq, oldest first, owner lines excluded (for speech). */
export function linesToSpeak(state, afterSeq) {
  const out = [];
  for (const m of state.meetings) {
    for (const line of m.transcript) {
      if (line.seq > afterSeq && line.speaker !== "owner") out.push(line);
    }
  }
  return out.sort((a, b) => a.seq - b.seq);
}

/** Per-agent spend rows, hire order, plus totals. */
export function costRows(state) {
  const rows = Object.values(state.agents).map((a) => ({
    id: a.id,
    name: a.name,
    team: a.team,
    budget_usd: a.budget_usd,
    spent_usd: a.spent_usd,
    ratio: a.budget_usd > 0 ? a.spent_usd / a.budget_usd : 0,
    over: a.budget_usd > 0 && a.spent_usd > a.budget_usd,
  }));
  return {
    rows,
    ratio: state.cap_usd > 0 ? state.spent_usd / state.cap_usd : 0,
  };
}

/** "$0.0123" style money: 4 decimals under a dollar, 2 above. */
export function usd(v) {
  const n = typeof v === "number" && Number.isFinite(v) ? v : 0;
  return "$" + (Math.abs(n) < 1 ? n.toFixed(4) : n.toFixed(2));
}

/** Human label for a run status. */
export function statusLabel(status, killed = false) {
  if (killed && !isEnded(status)) return "Stopping";
  return {
    planning: "Planning",
    awaiting_approval: "Needs your approval",
    running: "Working",
    finished: "Finished",
    failed: "Failed",
    halted: "Halted",
  }[status] || status;
}

/** Turn a snake_case trigger or role into words. */
export function words(s) {
  return String(s || "").replace(/_/g, " ");
}

/** Clamp a replay frame index to [0, n]. */
export function clampFrame(k, n) {
  if (!Number.isFinite(k)) return 0;
  return Math.max(0, Math.min(n, Math.trunc(k)));
}

/** Stream URL for live mode. */
export function streamUrl(runId, afterSeq) {
  return `/api/runs/${encodeURIComponent(runId)}/stream?after_seq=${Math.max(0, afterSeq | 0)}`;
}

/** Route from location.search: {mode: "lobby"|"live"|"replay", runId}. The lobby is the
 *  office with no project open (the start page). */
export function parseRoute(search) {
  const q = new URLSearchParams(search || "");
  if (q.get("replay")) return { mode: "replay", runId: q.get("replay") };
  if (q.get("run")) return { mode: "live", runId: q.get("run") };
  return { mode: "lobby", runId: null };
}

/** Escape text for innerHTML. */
export function esc(v) {
  return String(v === null || v === undefined ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
