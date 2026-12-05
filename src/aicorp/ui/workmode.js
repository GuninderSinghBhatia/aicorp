// Work modes (docs/superpowers/specs/2026-12-04-work-modes-design.md): the run's mode, the
// version being built, the task board and readable meeting notes, folded from the same
// events as state.js. Kept out of state.js on purpose: that snapshot must match
// bus/replay.snapshot() key for key. Pure: no DOM, no fetch.

const str = (v, d = "") => (typeof v === "string" ? v : d);
const strs = (v) => (Array.isArray(v) ? v.filter((x) => typeof x === "string") : []);

export const NOTE_KEYS = ["decided", "who", "cut", "risks"];
export const NOTE_LABELS = { decided: "Decided", who: "Who", cut: "Cut", risks: "Risks" };
export const TASK_COLUMNS = [
  ["todo", "To do"],
  ["assigned", "Building"],
  ["testing", "Testing"],
  ["passed", "Done"],
  ["failed", "Failed"],
];

export function initialWork() {
  return { mode: "project", style: "one_shot", factory: false, stage: 0, stageName: "", passed: [], tasks: [], notes: {} };
}

function setTask(w, id, fn) {
  const i = w.tasks.findIndex((t) => t.id === id);
  if (i < 0) return;
  const t = w.tasks[i];
  if (t.status === "passed" || t.status === "failed") return; // final, like runtime/tasks.py
  const tasks = w.tasks.slice();
  tasks[i] = fn({ ...t });
  w.tasks = tasks;
}

/** Fold one event. Never mutates `w`. Mirrors runtime/tasks.task_board: a failed verdict
 *  goes back to the builder; the server's task.failed marks a task out of attempts. */
export function reduceWork(w, ev) {
  const p = (ev && ev.payload) || {};
  const id = str(p.task_id);
  switch (ev && ev.type) {
    case "run.mode": {
      const mode = p.mode === "tasks" ? "tasks" : "project";
      return { ...w, mode, style: mode === "project" && p.style === "versions" ? "versions" : "one_shot" };
    }
    case "stage.started":
      return { ...w, stage: Number.isInteger(p.index) ? p.index : 0, stageName: str(p.name) };
    case "stage.passed":
      return { ...w, passed: [...w.passed, Number.isInteger(p.index) ? p.index : 0] };
    case "task.added":
      if (!id || w.tasks.some((t) => t.id === id)) return w;
      return { ...w, tasks: [...w.tasks, { id, title: str(p.title), spec: str(p.spec), criteria: strs(p.acceptance_criteria), status: "todo", assignee: "", attempts: 0, failures: [], factory: p.factory === true }] };
    case "task.assigned": {
      const n = { ...w };
      setTask(n, id, (t) => ({ ...t, status: "assigned", assignee: str(p.agent_name) }));
      return n;
    }
    case "task.done": {
      const n = { ...w };
      setTask(n, id, (t) => (t.status === "assigned" ? { ...t, status: "testing" } : t));
      return n;
    }
    case "task.verdict": {
      const n = { ...w };
      setTask(n, id, (t) => {
        if (t.status !== "testing") return t;
        return p.passed === true
          ? { ...t, status: t.factory ? "reviewing" : "passed", failures: [] }
          : { ...t, status: "assigned", attempts: t.attempts + 1, failures: strs(p.failures) };
      });
      return n;
    }
    case "task.failed": {
      const n = { ...w };
      setTask(n, id, (t) => ({ ...t, status: "failed" }));
      return n;
    }
    // Software factory: tested -> reviewing -> merging -> passed (runtime/tasks.py).
    case "run.factory":
      return { ...w, factory: true };
    case "task.reviewed": {
      const n = { ...w };
      setTask(n, id, (t) => {
        if (t.status !== "reviewing") return t;
        return p.approved === true ? { ...t, status: "merging" }
          : { ...t, status: "assigned", attempts: t.attempts + 1, failures: ["review asked for changes"] };
      });
      return n;
    }
    case "task.merged": {
      const n = { ...w };
      setTask(n, id, (t) => (t.status === "merging" ? { ...t, status: "passed" } : t));
      return n;
    }
    case "task.conflict": {
      const n = { ...w };
      setTask(n, id, (t) => (t.status === "merging"
        ? { ...t, status: "assigned", assignee: str(p.fixer_name) || t.assignee, failures: strs(p.files).map((f) => `merge conflict: ${f}`) }
        : t));
      return n;
    }
    case "task.merge_decided": {
      const n = { ...w };
      setTask(n, id, (t) => (t.status === "merging" && p.approve !== true
        ? { ...t, status: "assigned", attempts: t.attempts + 1, failures: [`owner: ${str(p.note) || "sent back"}`] }
        : t));
      return n;
    }
    case "meeting.decision": {
      const notes = cleanNotes(p.notes, p.decision);
      const mid = str(p.meeting_id);
      return mid ? { ...w, notes: { ...w.notes, [mid]: notes } } : w;
    }
    default:
      return w;
  }
}

/** Notes with the four headings; an older plain-text decision becomes the "decided" line. */
export function cleanNotes(raw, decision) {
  const out = { decided: [], who: [], cut: [], risks: [] };
  if (raw && typeof raw === "object") for (const k of NOTE_KEYS) out[k] = strs(raw[k]).slice(0, 4);
  if (!NOTE_KEYS.some((k) => out[k].length) && typeof decision === "string" && decision.trim()) out.decided = [decision.trim()];
  return out;
}

/** [[label, items]] for the headings that have something. */
export function noteSections(notes) {
  return NOTE_KEYS.filter((k) => notes && notes[k] && notes[k].length).map((k) => [NOTE_LABELS[k], notes[k]]);
}

/** {todo: [...], assigned: [...], ...} for the task board columns. */
export function taskColumns(w) {
  const cols = Object.fromEntries(TASK_COLUMNS.map(([k]) => [k, []]));
  for (const t of w.tasks) (cols[t.status] ||= []).push(t);
  return cols;
}

/** Short label for the runs list. */
export function modeLabel(mode, style) {
  if (mode === "tasks") return "Tasks";
  return style === "versions" ? "Project · versions" : "Project";
}

/** The body of POST /api/runs for the prompt bar's choices. */
export function startBody(goal, template, mode, style) {
  const body = { goal };
  if (template) body.template = template;
  if (mode === "tasks") body.mode = "tasks";
  else if (style === "versions") { body.mode = "project"; body.style = "versions"; }
  return body;
}

/** Headline and lines of the "version ready" / "tasks done" dialogs. */
export function reviewCopy(pending) {
  const p = (pending && pending.payload) || {};
  if (pending && pending.kind === "version_review") {
    const n = (Number.isInteger(p.index) ? p.index : 0) + 1;
    return {
      title: `Version ${n} of ${p.total || "?"}${p.name ? ` (${p.name})` : ""} is ready`,
      next: p.next_name ? `Build version ${n + 1}: ${p.next_name}` : "Build the next version",
      nextGoal: str(p.next_goal),
      summary: str(p.summary),
      checks: p.checks && typeof p.checks === "object" ? p.checks : {},
    };
  }
  if (pending && pending.kind === "tasks_review") {
    const passed = Number.isInteger(p.passed) ? p.passed : 0;
    const failed = Number.isInteger(p.failed) ? p.failed : 0;
    return {
      title: `${passed} task${passed === 1 ? "" : "s"} done${failed ? `, ${failed} failed` : ""}`,
      tasks: Array.isArray(p.tasks) ? p.tasks : [],
    };
  }
  return null;
}
