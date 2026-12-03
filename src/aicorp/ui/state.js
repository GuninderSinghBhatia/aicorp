// Company state derived ONLY from the event stream. FROZEN exports (Phase 0); stream S2
// implements. Rules: docs/event-stream.md. Must match aicorp.bus.replay.snapshot()
// exactly (same JSON keys and values) — an integration test compares them on
// tests/fixtures/v4_*.events.json. Pure: no DOM, no fetch, no Date.now().
//
// Missing payload keys fold to the CompanySnapshot defaults ("" / 0 / [] / null), and object
// keys are built in CompanySnapshot / AgentView / MemoView / MeetingView / TranscriptLine /
// PendingView field order, because the integration test compares JSON key order too.
// org.rejected is not folded (a rejected run stays awaiting_approval until run.failed).
//
// reduce() never mutates its input: it copies the top-level object and only the parts an
// event touches (structural sharing), so states kept for replay scrubbing stay valid.

export const ACTIVITY_WINDOW = 20;

const ENDED = new Set(["finished", "failed", "halted"]);

/** Empty snapshot (same keys and defaults as CompanySnapshot). */
export function initialState() {
  return {
    run_id: "",
    goal: "",
    template: "",
    status: "planning",
    failure_reason: null,
    cap_usd: 0.0,
    spent_usd: 0.0,
    killed: false,
    hiring_frozen: false,
    proposal: null,
    pending: null,
    agents: {},
    memos: [],
    meetings: [],
    artifacts: {},
    verdict: null,
    backup: null, // GitHub backup: {ok, repo, url, error} of the latest upload
    tasks: [], // shared task board (TaskView), creation order
    last_seq: 0,
    event_count: 0,
  };
}

// Wrong type = missing (docs/event-stream.md "Edge cases"; same rules as bus/replay.py).
const str = (v, d = "") => (typeof v === "string" ? v : d);
const opt = (v) => (typeof v === "string" ? v : null); // nullable string fields
const list = (v) => (Array.isArray(v) ? v.filter((x) => typeof x === "string") : []);
const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : 0.0);
const int = (v) => (Number.isInteger(v) ? v : 0);
const anyJson = (v) => (v === undefined ? null : v); // owner_input: any JSON value

function setAgent(s, id, patch) {
  s.agents = { ...s.agents, [id]: { ...s.agents[id], ...patch } };
}

function hasAgent(s, id) {
  return typeof id === "string" && Object.prototype.hasOwnProperty.call(s.agents, id);
}

const TASK_STATUSES = new Set(["todo", "in_progress", "blocked", "done"]);

/** Replace the task with id `taskId` by fn(copy); no such task = no change. */
function updateTask(s, taskId, fn) {
  const i = s.tasks.findIndex((t) => t.id === taskId);
  if (i < 0) return;
  const tasks = s.tasks.slice();
  tasks[i] = fn({ ...tasks[i] });
  s.tasks = tasks;
}

function updateMeeting(s, meetingId, fn) {
  const i = s.meetings.findIndex((m) => m.id === meetingId);
  if (i < 0) return;
  const meetings = s.meetings.slice();
  meetings[i] = fn({ ...meetings[i] });
  s.meetings = meetings;
}

/** Fold one event (wire JSON) into state. Returns the new state; must not mutate `state`
 *  in a way that breaks earlier references kept for replay scrubbing. */
export function reduce(state, event) {
  const s = { ...state };
  const p = event.payload || {};
  const seq = typeof event.seq === "number" ? event.seq : 0; // no seq counts as seq 0
  s.last_seq = seq;
  s.event_count = state.event_count + 1;

  switch (event.type) {
    case "run.started":
      s.run_id = str(event.run_id);
      s.goal = str(p.goal);
      s.template = str(p.template);
      s.cap_usd = num(p.budget_usd);
      s.status = "planning";
      break;
    case "org.template_selected":
      s.template = str(p.template);
      break;
    case "org.proposed":
      s.proposal = p;
      break;
    case "human.interrupt":
      s.pending = { kind: str(p.kind), seq, payload: p };
      if (p.kind === "org_approval") s.status = "awaiting_approval";
      break;
    case "human.reply":
      s.pending = null;
      break;
    case "org.approved":
      s.status = "running";
      s.proposal = p;
      break;
    case "killswitch.engaged":
      s.killed = true;
      break;
    case "freeze.on":
      s.hiring_frozen = true;
      break;
    case "freeze.off":
      s.hiring_frozen = false;
      break;
    case "run.finished":
      s.status = "finished";
      s.failure_reason = null;
      s.pending = null;
      break;
    case "run.failed":
      s.status = p.status === "halted" ? "halted" : "failed";
      s.failure_reason = opt(p.reason);
      s.pending = null;
      break;
    case "test.verdict":
      s.verdict = p;
      break;
    case "backup.pushed":
      s.backup = { ok: true, repo: str(p.repo), url: str(p.url), error: "" };
      break;
    case "backup.failed": {
      const prev = state.backup || {};
      s.backup = { ok: false, repo: str(p.repo) || prev.repo || "", url: prev.url || "", error: str(p.error) };
      break;
    }

    case "agent.hired": {
      const id = event.target_id;
      if (typeof id !== "string" || id === "") break; // no target: ignored
      // a re-hire of a known id replaces the agent in place (object keys keep their position)
      s.agents = {
        ...s.agents,
        [id]: {
          id,
          name: str(p.name),
          role: str(p.role),
          team: str(p.team),
          parent_id: opt(p.parent_id),
          reports_to: str(p.reports_to),
          protected: p.protected === true,
          budget_usd: num(p.budget_usd),
          spent_usd: 0.0,
          status: "active",
          unread: 0,
          last_active_seq: 0,
          blocked_seq: 0,
          activity: "idle",
        },
      };
      break;
    }
    case "agent.idle":
    case "agent.reactivated":
    case "agent.retired": {
      const id = event.target_id;
      if (hasAgent(s, id)) {
        const status = { "agent.idle": "idle", "agent.reactivated": "active", "agent.retired": "retired" }[event.type];
        setAgent(s, id, { status });
      }
      break;
    }
    case "budget.charged": {
      const usd = num(p.usd);
      s.spent_usd = state.spent_usd + usd;
      if (hasAgent(s, event.actor_id)) {
        setAgent(s, event.actor_id, { spent_usd: s.agents[event.actor_id].spent_usd + usd });
      }
      break;
    }
    case "budget.allocated":
      if (hasAgent(s, event.target_id)) setAgent(s, event.target_id, { budget_usd: num(p.new) });
      break;
    case "agent.reparented":
      if (hasAgent(s, event.target_id)) {
        setAgent(s, event.target_id, { parent_id: opt(p.new_parent_id), reports_to: str(p.reports_to) });
      }
      break;
    case "llm.call":
    case "tool.call":
      if (hasAgent(s, event.actor_id)) setAgent(s, event.actor_id, { last_active_seq: seq });
      break;
    case "tool.denied":
      if (hasAgent(s, event.actor_id)) setAgent(s, event.actor_id, { blocked_seq: seq });
      break;
    case "budget.exceeded":
      if (p.scope === "agent" && hasAgent(s, p.agent_id)) setAgent(s, p.agent_id, { blocked_seq: seq });
      break;

    case "memo.sent": {
      const to = event.target_id;
      s.memos = [
        ...state.memos,
        {
          id: str(p.memo_id),
          seq,
          kind: str(p.kind),
          from_id: str(event.actor_id),
          to_id: str(to),
          subject: str(p.subject),
          body: str(p.body),
          artifact_refs: list(p.artifact_refs),
          thread_id: opt(p.thread_id),
          read: false,
        },
      ];
      if (hasAgent(s, to)) {
        setAgent(s, to, { unread: s.agents[to].unread + 1 });
        // task board: a task memo to a non-protected agent is a new task
        if (str(p.kind) === "task" && !s.agents[to].protected) {
          s.tasks = [
            ...state.tasks,
            { id: str(p.memo_id), seq, title: str(p.subject), owner_id: to, created_by: str(event.actor_id), status: "todo", note: "", updated_seq: seq },
          ];
        }
      }
      break;
    }
    case "memo.read": {
      const i = state.memos.findIndex((m) => m.id === event.target_id);
      if (i >= 0 && !state.memos[i].read) {
        const memo = { ...state.memos[i], read: true };
        const memos = state.memos.slice();
        memos[i] = memo;
        s.memos = memos;
        if (hasAgent(s, memo.to_id)) {
          setAgent(s, memo.to_id, { unread: Math.max(0, s.agents[memo.to_id].unread - 1) });
        }
        updateTask(s, memo.id, (t) => {
          if (t.status === "todo") {
            t.status = "in_progress";
            t.updated_seq = seq;
          }
          return t;
        });
      }
      break;
    }

    case "meeting.started":
      s.meetings = [
        ...state.meetings,
        {
          id: str(event.id),
          seq,
          trigger: str(p.trigger),
          agenda: str(p.agenda),
          participant_names: list(p.participant_names),
          max_rounds: int(p.max_rounds),
          transcript: [],
          decision: null,
          owner_input: null,
          open: true,
        },
      ];
      break;
    case "meeting.message":
      updateMeeting(s, p.meeting_id, (m) => {
        m.transcript = [...m.transcript, { seq, round: int(p.round), speaker: str(p.speaker), text: str(p.text) }];
        return m;
      });
      break;
    case "meeting.decision":
      updateMeeting(s, p.meeting_id, (m) => {
        m.decision = opt(p.decision);
        m.owner_input = anyJson(p.owner_input);
        m.open = false;
        return m;
      });
      break;

    case "task.updated":
      updateTask(s, p.task_id, (t) => {
        if (typeof p.status === "string" && TASK_STATUSES.has(p.status)) t.status = p.status;
        if (typeof p.owner_id === "string" && hasAgent(s, p.owner_id)) t.owner_id = p.owner_id;
        t.note = str(p.note);
        t.updated_seq = seq;
        return t;
      });
      break;
    case "budget.topped_up":
      s.cap_usd = num(p.new_cap);
      break;

    case "artifact.written":
      s.artifacts = { ...state.artifacts, [str(p.path)]: str(p.artifact_id) };
      break;
    default:
      break;
  }
  return s;
}

/** Fold a list of events from initialState(). */
export function foldAll(events) {
  let s = initialState();
  for (const e of events) s = reduce(s, e);
  return s;
}

/** Derived activity of one agent (docs/event-stream.md section 3). */
function activityOf(agent, state) {
  if (agent.status === "retired") return "retired";
  if (ENDED.has(state.status)) return "idle";
  if (state.pending !== null || state.killed) return "idle"; // waiting on the owner, or stopping
  if (agent.status === "idle") return "idle";
  if (agent.blocked_seq > agent.last_active_seq) return "blocked";
  if (agent.last_active_seq > 0 && state.last_seq - agent.last_active_seq <= ACTIVITY_WINDOW) return "working";
  return "idle";
}

/** A copy of state with every agent's derived `activity` filled in. */
export function view(state) {
  const agents = {};
  for (const [id, a] of Object.entries(state.agents)) agents[id] = { ...a, activity: activityOf(a, state) };
  return { ...state, agents };
}
