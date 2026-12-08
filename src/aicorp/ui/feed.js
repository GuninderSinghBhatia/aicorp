// View-layer extras folded from the SAME event stream as state.js (which stays frozen):
// the activity feed, sandbox count, agent models and last-seen times. Pure, no DOM.
// Nothing here is fetched from REST; replay folds it frame by frame like state.js.

export const FEED_MAX = 80;

// Events too frequent or too internal for the feed.
// agent.said is chatter: it reaches the owner only in an open room, never in the feed.
const QUIET = new Set(["llm.call", "budget.charged", "memo.read", "meeting.message", "agent.said", "freeze.off", "span.started", "span.ended"]);

export function initialExtras() {
  return { feed: [], sandboxes: 0, models: {}, seen: {}, testing: false, lastTs: "", sandbox: {}, repo: null, files: null };
}

// ---- V7: per-agent sandboxes and the project repo, folded from their events ----------------

const SHARED = "shared"; // the run's one shared sandbox (per-agent sandboxes off) has no owner
const MAX_HITS = 8;
const MAX_LIST = 20;
const str = (v, d = "") => (typeof v === "string" ? v : d);
const num = (v, d = 0) => (typeof v === "number" && Number.isFinite(v) ? v : d);

/** The sandbox entry for an owner id ("" = the shared one), created on first sight. */
function sandboxEntry(map, owner) {
  const key = owner || SHARED;
  return map[key] || { key, owner: owner || "", kind: "", isolated: true, status: "running", limits: null, reason: "", usd: 0, seconds: 0, hits: [], startedTs: "" };
}

function foldSandbox(map, ev, p) {
  const owner = str(p.owner) || (ev.type === "sandbox.limit_hit" ? str(p.agent) : "") || (ev.type === "sandbox.charged" ? str(ev.actor_id) : "");
  const cur = sandboxEntry(map, owner);
  const e = { ...cur, hits: cur.hits };
  switch (ev.type) {
    case "sandbox.started":
      e.status = "running";
      e.kind = str(p.kind, e.kind);
      e.isolated = p.isolated === false ? false : e.kind !== "subprocess";
      e.limits = p.limits && typeof p.limits === "object" ? p.limits : e.limits;
      e.startedTs = str(ev.ts, e.startedTs);
      e.reason = "";
      break;
    case "sandbox.closed":
    case "sandbox.destroyed":
      e.status = "destroyed";
      e.kind = str(p.kind, e.kind);
      e.reason = str(p.reason, e.reason);
      break;
    case "sandbox.limit_hit":
      e.hits = [...e.hits, { limit: str(p.limit, "limit"), ts: str(ev.ts) }].slice(-MAX_HITS);
      break;
    case "sandbox.charged":
      e.usd = cur.usd + num(p.usd);
      e.seconds = cur.seconds + num(p.seconds);
      break;
    default:
      return map;
  }
  return { ...map, [e.key]: e };
}

const MAX_FILE_LOG = 200;

/** The run's folder on the owner's PC: who created, edited or deleted which file (newest last),
 *  each agent's current file, and the branch the work went back on (existing folders). */
function foldFiles(files, ev, p) {
  const f = files || { log: [], current: {}, root: "", handedBack: null, waiting: [], applied: null };
  const waiting = Array.isArray(f.waiting) ? f.waiting : [];
  const paths = Array.isArray(p.paths) ? p.paths.filter((x) => typeof x === "string" && x) : [];
  if (ev.type === "workspace.handed_back") {
    return { ...f, handedBack: { branch: str(p.branch), sha: str(p.sha), source: str(p.source), ts: str(ev.ts) } };
  }
  if (ev.type === "workspace.delete_held") {
    return { ...f, waiting: [...waiting.filter((w) => !paths.includes(w)), ...paths] };
  }
  if (ev.type === "workspace.delete_decided") {
    return { ...f, waiting: waiting.filter((w) => !paths.includes(w)) };
  }
  if (ev.type === "workspace.applied") {
    return { ...f, applied: { target: str(p.target), sha: str(p.sha), total: Number(p.total) || 0, ts: str(ev.ts) } };
  }
  const changes = Array.isArray(p.changes) ? p.changes : [];
  const by = str(ev.actor_id);
  const rows = changes.map((c) => ({ action: str(c && c.action, "edited"), path: str(c && c.path), by, who: str(p.by), ts: str(ev.ts) }))
    .filter((r) => r.path);
  const current = { ...f.current };
  const last = [...rows].reverse().find((r) => r.action !== "deleted");
  if (by && by !== "system" && last) current[by] = last.path;
  return { ...f, root: str(p.root, f.root), current, log: [...f.log, ...rows].slice(-MAX_FILE_LOG) };
}

/** The project repo: branches, pushes, pull requests, refusals and the token's fate. */
function foldRepo(repo, ev, p) {
  const r = repo || { name: "", url: "", private: true, branches: {}, prs: {}, pushes: [], denied: [], revoked: null, commits: 0, pushesLastHour: 0 };
  const n = { ...r };
  switch (ev.type) {
    case "repo.created":
      n.name = str(p.repo, r.name);
      n.url = str(p.url, r.url);
      n.private = p.private !== false;
      break;
    case "repo.branch_created":
      n.branches = { ...r.branches, [str(p.branch)]: { name: str(p.branch), sha: str(p.sha), by: str(ev.actor_id), pushes: 0 } };
      break;
    case "repo.pushed": {
      const b = r.branches[str(p.branch)] || { name: str(p.branch), by: str(ev.actor_id), pushes: 0 };
      n.branches = { ...r.branches, [b.name]: { ...b, sha: str(p.sha), pushes: b.pushes + 1 } };
      n.pushes = [...r.pushes, { branch: b.name, sha: str(p.sha), by: str(ev.actor_id), ts: str(ev.ts) }].slice(-MAX_LIST);
      n.commits = num(p.commits_in_run, r.commits + 1);
      n.pushesLastHour = num(p.pushes_last_hour, r.pushesLastHour);
      break;
    }
    case "repo.pr_opened":
      n.prs = { ...r.prs, [num(p.pr)]: { number: num(p.pr), branch: str(p.branch), title: str(p.title), head: str(p.head_sha), url: str(p.url), state: "open", by: str(ev.actor_id) } };
      break;
    case "repo.merged": {
      const k = num(p.pr);
      const pr = r.prs[k] || { number: k, branch: str(p.branch), title: "", head: str(p.head_sha), url: "", by: "" };
      n.prs = { ...r.prs, [k]: { ...pr, state: "merged", mergeSha: str(p.sha), mergedBy: str(ev.actor_id) } };
      break;
    }
    case "repo.denied":
      n.denied = [...r.denied, { tool: str(p.tool), reason: str(p.reason), by: str(ev.actor_id), ts: str(ev.ts) }].slice(-MAX_LIST);
      break;
    case "repo.token_revoked":
      n.revoked = { reason: str(p.reason), ts: str(ev.ts), backend: str(p.backend) };
      if (!n.name && str(p.repo)) n.name = str(p.repo);
      break;
    default:
      return repo;
  }
  return n;
}

function slim(ev) {
  const p = ev.payload || {};
  const keep = {};
  for (const k of ["name", "role", "subject", "kind", "tool", "reason", "path", "passed", "attempt", "agenda", "trigger",
    "decision", "scope", "template", "status", "approved", "skipped", "model", "from_model", "level", "message",
    "repo", "branch", "number", "pr", "owner", "limit", "sha", "reason", "agent_name", "seconds", "usd",
    "total", "by", "target"]) {
    if (p[k] !== undefined && (typeof p[k] !== "object" || p[k] === null)) keep[k] = p[k];
  }
  // Folder events: a few of their files, enough for the feed line (the Files panel has all).
  if (String(ev.type).startsWith("workspace.")) {
    if (Array.isArray(p.changes)) {
      keep.changes = p.changes.slice(0, 200).filter((c) => c && typeof c === "object")
        .map((c) => ({ action: str(c.action), path: str(c.path) }));
    }
    if (Array.isArray(p.paths)) keep.paths = p.paths.slice(0, 3).filter((x) => typeof x === "string");
  }
  return { seq: ev.seq, ts: typeof ev.ts === "string" ? ev.ts : "", type: ev.type, actor: ev.actor_id, target: ev.target_id, p: keep };
}

/** Fold one event into the extras (never mutates the input). */
export function reduceExtras(x, ev) {
  const n = { ...x };
  const p = ev.payload || {};
  if (typeof ev.ts === "string") n.lastTs = ev.ts;
  if (typeof ev.actor_id === "string" && ev.actor_id && typeof ev.ts === "string") n.seen = { ...x.seen, [ev.actor_id]: ev.ts };
  switch (ev.type) {
    case "agent.hired":
      if (typeof ev.target_id === "string" && typeof p.model === "string") n.models = { ...x.models, [ev.target_id]: p.model };
      break;
    case "sandbox.started":
    case "sandbox.closed":
    case "sandbox.destroyed":
    case "sandbox.limit_hit":
    case "sandbox.charged":
      n.sandbox = foldSandbox(x.sandbox, ev, p);
      n.sandboxes = Object.values(n.sandbox).filter((e) => e.status === "running").length;
      break;
    case "sandbox.killed":
      n.sandboxes = Math.max(0, x.sandboxes - 1);
      break;
    case "repo.created":
    case "repo.branch_created":
    case "repo.pushed":
    case "repo.pr_opened":
    case "repo.merged":
    case "repo.denied":
    case "repo.token_revoked":
      n.repo = foldRepo(x.repo, ev, p);
      break;
    case "workspace.changed":
    case "workspace.handed_back":
    case "workspace.delete_held":
    case "workspace.delete_decided":
    case "workspace.applied":
      n.files = foldFiles(x.files, ev, p);
      break;
    case "test.started":
      n.testing = true;
      break;
    case "test.verdict":
    case "run.finished":
    case "run.failed":
      n.testing = false;
      if (ev.type !== "test.verdict") {
        n.sandboxes = 0;
        // the run is over: every sandbox of it is gone (the runtime destroys them all)
        n.sandbox = Object.fromEntries(Object.entries(x.sandbox).map(([k, e]) => [k, e.status === "running" ? { ...e, status: "destroyed", reason: e.reason || "run ended" } : e]));
      }
      break;
    default:
      break;
  }
  if (!QUIET.has(ev.type) && !(ev.type === "tool.call" && p.tool === "send_memo")) {
    const feed = x.feed.length >= FEED_MAX ? x.feed.slice(1) : x.feed.slice();
    feed.push(slim(ev));
    n.feed = feed;
  }
  return n;
}

/** Severity of a feed item: "alert" (red), "warn" (amber), "owner" (cobalt), "good" (green), "info". */
export function feedLevel(item) {
  const t = item.type;
  if (["killswitch.engaged", "run.failed", "security.flagged", "budget.exceeded", "sandbox.killed"].includes(t)) return "alert";
  if (t === "repo.merged" || t === "workspace.handed_back" || t === "workspace.applied") return "good";
  if (t === "workspace.delete_held") return "warn";
  if (["repo.denied", "sandbox.limit_hit"].includes(t)) return "warn";
  if (t === "test.verdict") return item.p.passed ? "good" : "alert";
  if (["tool.denied", "budget.warning", "freeze.on", "alert.raised", "llm.fallback", "org.rejected", "tool.approval_requested"].includes(t)) return "warn";
  if (t === "org.approved") return item.actor === "owner" ? "owner" : "info";
  if (["human.interrupt", "human.reply", "run.started"].includes(t)) return "owner";
  if (["run.finished", "artifact.written"].includes(t)) return "good";
  return "info";
}

/** One readable line for a feed item. name(id) maps an actor/target id to a display name. */
export function feedText(item, name) {
  const a = name(item.actor);
  const tg = name(item.target);
  const p = item.p;
  switch (item.type) {
    case "run.started": return "You started the run";
    case "org.template_selected": return `${a} picked the ${String(p.template || "").replace(/_/g, " ")} template`;
    case "org.proposed": return `${a} proposed an org chart`;
    // Only the owner's click is "you": a small job is approved by the system (auto_approve_small).
    case "org.approved": return item.actor === "owner" ? "You approved the org" : "Org approved automatically (small job)";
    case "org.rejected": return "You rejected the org";
    case "agent.hired": return `${a} hired ${p.name || tg}${p.role ? ` (${String(p.role).replace(/_/g, " ")})` : ""}`;
    case "agent.retired": return `${tg} retired`;
    case "agent.idle": return `${tg} went idle`;
    case "agent.reactivated": return `${tg} is back at work`;
    case "agent.reparented": return `${tg} now reports elsewhere`;
    case "persona.updated": return item.actor === "owner" ? `You changed ${tg}'s persona` : `HR gave ${tg} a different persona`;
    case "memo.sent": return `${a} to ${tg}: ${p.subject || p.kind || "memo"}`;
    case "tool.call": return `${a} used ${p.tool || "a tool"}`;
    case "tool.denied": return `${a} was denied ${p.tool || "a tool"}`;
    case "tool.approval_requested": return `${a} asks to use ${p.tool || "a tool"}`;
    case "artifact.written": return `${a} wrote ${p.path || "a file"}`;
    case "test.started": return `${a} started testing (attempt ${p.attempt ?? 1})`;
    case "test.prepared": return `${a} prepared the acceptance tests`;
    case "test.verdict": return `Verdict: ${p.passed ? "passed" : "failed"} (attempt ${p.attempt ?? 1})`;
    case "budget.warning": return "Spend is close to the cap";
    case "budget.exceeded": return p.scope === "agent" ? "An agent went over its budget" : "The company went over its cap";
    case "budget.allocated": return `${tg} got a new budget`;
    case "freeze.on": return "Hiring frozen";
    case "meeting.started": return `Meeting: ${p.agenda || String(p.trigger || "").replace(/_/g, " ")}`;
    case "meeting.decision": return `Meeting decided: ${p.decision || "no decision"}`;
    case "human.interrupt": return p.kind === "org_approval" ? "Waiting for you: approve the org" : "Waiting for you: your turn in the meeting";
    case "human.reply": return p.skipped ? "You skipped your turn" : "You answered";
    case "killswitch.engaged": return "Kill switch engaged";
    case "sandbox.started": return `Sandbox started${p.kind ? ` (${p.kind})` : ""}`;
    case "sandbox.closed": return "Sandbox closed";
    case "sandbox.killed": return "Sandbox killed";
    case "sandbox.destroyed": return `${p.agent_name || p.owner ? `${p.agent_name || p.owner}'s sandbox` : "A sandbox"} was destroyed${p.reason ? ` (${p.reason})` : ""}`;
    case "sandbox.limit_hit": return `${a} hit a sandbox limit${p.limit ? `: ${p.limit}` : ""}`;
    case "sandbox.charged": return `${a} billed for sandbox time`;
    case "workspace.changed": {
      const ch = Array.isArray(p.changes) ? p.changes : [];
      const total = Number(p.total) || ch.length;
      const who = item.actor && item.actor !== "system" ? a : p.by || a;
      if (total === 1 && ch[0]) return `${who} ${ch[0].action || "edited"} ${ch[0].path}`;
      const n = (k) => ch.filter((c) => c.action === k).length;
      const bits = [["created", n("created")], ["edited", n("edited")], ["deleted", n("deleted")]].filter(([, k]) => k).map(([w, k]) => `${w} ${k}`);
      return `${who} changed ${total} files${bits.length ? ` (${bits.join(", ")})` : ""}`;
    }
    case "workspace.handed_back": return `Work handed back to your folder as branch ${p.branch || ""}`.trim();
    case "workspace.delete_held": {
      const ps = Array.isArray(p.paths) ? p.paths : [];
      const what = ps.length === 1 ? ps[0] : `${Number(p.total) || ps.length} files`;
      return `${item.actor && item.actor !== "system" ? a : p.by || a} wants to delete ${what}: waiting for you (Files)`;
    }
    case "workspace.delete_decided": {
      const ps = Array.isArray(p.paths) ? p.paths : [];
      const what = ps.length === 1 ? ps[0] : `${Number(p.total) || ps.length} files`;
      return p.decision === "approved" ? `You approved deleting ${what}` : `You kept ${what}`;
    }
    case "workspace.applied": return `Applied ${Number(p.total) || 0} change${Number(p.total) === 1 ? "" : "s"} to ${p.target || "your folder"}`;
    case "repo.created": return `Repo created${p.repo ? `: ${p.repo}` : ""}`;
    case "repo.branch_created": return `${a} opened branch ${p.branch || ""}`.trim();
    case "repo.pushed": return `${a} pushed${p.branch ? ` to ${p.branch}` : ""}${p.sha ? ` (${String(p.sha).slice(0, 7)})` : ""}`;
    case "repo.pr_opened": return `${a} opened a pull request${p.number || p.pr ? ` #${p.number || p.pr}` : ""}`;
    case "repo.merged": return `Pull request${p.number || p.pr ? ` #${p.number || p.pr}` : ""} merged after the tester passed it`;
    case "repo.denied": return `Repo action refused${p.reason ? `: ${p.reason}` : ""}`;
    case "repo.token_revoked": return "Repo access revoked";
    case "hr.report": return "HR filed a payroll report";
    case "template.saved": return "Org saved as a template";
    case "eval.hidden_tests": return "Hidden tests ran";
    case "llm.fallback": return `${a} fell back to another model`;
    case "security.flagged": return `Security flag on ${a}`;
    case "alert.raised": return `Alert: ${p.message || p.reason || "check the run"}`;
    case "run.done_declared": return `${a} declared the work done`;
    case "run.resumed": return "Run resumed";
    case "run.finished": return "Run finished";
    case "run.failed": return `Run ${p.status === "halted" ? "halted" : "failed"}${p.reason ? `: ${p.reason}` : ""}`;
    default: return item.type;
  }
}

/** "now", "42s", "5m", "3h" between two ISO timestamps (to defaults to the newest event). */
export function ago(ts, to) {
  const a = Date.parse(ts);
  const b = Date.parse(to);
  if (!Number.isFinite(a) || !Number.isFinite(b)) return "";
  const s = Math.max(0, Math.round((b - a) / 1000));
  if (s < 5) return "now";
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  return `${Math.floor(s / 3600)}h`;
}

/**
 * Kanban cards from task memos (a view(state)): TODO = task not yet read, DOING = read and
 * the assignee has not reported back, REVIEW = assignee reported back (status/review memo
 * after the task) and no passing verdict yet, DONE = reported back and the verdict passed,
 * or the run finished.
 */
export function kanban(state) {
  const cols = { todo: [], doing: [], review: [], done: [] };
  const passed = Boolean(state.verdict && state.verdict.passed) || state.status === "finished";
  for (const m of state.memos) {
    if (m.kind !== "task") continue;
    const back = state.memos.some((x) => x.seq > m.seq && x.from_id === m.to_id && ["status", "review", "answer"].includes(x.kind));
    const card = { id: m.id, title: m.subject, to_id: m.to_id };
    if (back && passed) cols.done.push(card);
    else if (back) cols.review.push(card);
    else if (m.read) cols.doing.push(card);
    else cols.todo.push(card);
  }
  return cols;
}
