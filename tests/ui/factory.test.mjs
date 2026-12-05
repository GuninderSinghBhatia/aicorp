// node --test tests/ui
// Software factory panel (ui/factory.js): columns and card text from GET /api/runs/{id}/factory.

import { test } from "node:test";
import assert from "node:assert/strict";

import { FACTORY_COLUMNS, cardText, columns, headerText } from "../../src/aicorp/ui/factory.js";
import { initialWork, reduceWork, taskColumns } from "../../src/aicorp/ui/workmode.js";

const task = (id, status, extra = {}) => ({
  id, title: `task ${id}`, status, depends_on: [], files: [], assignee_name: "", attempts: 0,
  max_attempts: 3, branch: `task/${id}`, blocked: null, reviews: [], merged_sha: null,
  pr_number: null, pr_url: null, escalations: [], tags: [], cost_usd: 0, ...extra,
});

test("columns() groups tasks by status in factory order", () => {
  const cols = columns([task("T1", "todo"), task("T2", "assigned"), task("T3", "testing"),
    task("T4", "reviewing"), task("T5", "merging"), task("T6", "passed"), task("T7", "failed")]);
  assert.deepEqual(FACTORY_COLUMNS.map(([k]) => k),
    ["todo", "assigned", "testing", "reviewing", "merging", "passed", "failed"]);
  assert.deepEqual(Object.values(cols).map((c) => c.map((t) => t.id)),
    [["T1"], ["T2"], ["T3"], ["T4"], ["T5"], ["T6"], ["T7"]]);
  assert.deepEqual(columns([task("T9", "weird")]).todo.map((t) => t.id), ["T9"]);
});

test("cardText() shows blocked reason, attempts n/max, reviews, PR and cost", () => {
  const c = cardText(task("T2", "todo", { blocked: "waiting for T1" }));
  assert.ok(c.lines.includes("waiting for T1"));
  const b = cardText(task("T3", "assigned", { assignee_name: "builder-2", attempts: 2,
    reviews: [{ specialty: "security", approved: true, blockers: 0 },
      { specialty: "tests", approved: false, blockers: 1 }],
    pr_number: 4, pr_url: "https://x/pr/4", cost_usd: 0.1234, escalations: ["ceo"] }));
  assert.equal(b.attempts, "2/3");
  assert.equal(b.who, "builder-2");
  assert.deepEqual(b.reviews, ["✔ security", "✖ tests"]);
  assert.deepEqual([b.pr, b.prUrl], ["PR #4", "https://x/pr/4"]);
  assert.equal(b.cost, "$0.12");
  assert.ok(b.lines.includes("escalated to the CEO"));
  assert.equal(cardText(task("T1", "todo")).attempts, "");
});

test("headerText() sums the pool, retries, escalations and cost", () => {
  const h = headerText({ pool: { max: 3, busy: 2 }, totals: { todo: 1, in_progress: 2, passed: 3,
    failed: 0, retries: 4, reviews_rejected: 1, escalations: 1, cost_usd: 1.5 } });
  assert.equal(h, "Workers 2/3 · 3 merged · 4 retries · 1 review rejected · 1 escalation · $1.50");
});

test("the task board mirror follows factory statuses", () => {
  const ev = (type, payload) => ({ type, payload, seq: 1 });
  let w = [ev("run.factory", { size: "medium" }),
    ev("task.added", { task_id: "T1", title: "a", factory: true }),
    ev("task.assigned", { task_id: "T1", agent_name: "b" }),
    ev("task.done", { task_id: "T1" }),
    ev("task.verdict", { task_id: "T1", passed: true })].reduce(reduceWork, initialWork());
  assert.equal(w.factory, true);
  assert.equal(w.tasks[0].status, "reviewing");
  w = reduceWork(w, ev("task.reviewed", { task_id: "T1", approved: true }));
  assert.equal(w.tasks[0].status, "merging");
  w = reduceWork(w, ev("task.conflict", { task_id: "T1", files: ["a.py"], fixer_name: "fixer" }));
  assert.deepEqual([w.tasks[0].status, w.tasks[0].assignee], ["assigned", "fixer"]);
  w = ["task.done", "task.verdict", "task.reviewed"].reduce((acc, t) =>
    reduceWork(acc, ev(t, { task_id: "T1", passed: true, approved: true })), w);
  w = reduceWork(w, ev("task.merged", { task_id: "T1", sha: "s" }));
  assert.equal(w.tasks[0].status, "passed");
  assert.deepEqual(taskColumns(w).passed.map((t) => t.id), ["T1"]);
});
