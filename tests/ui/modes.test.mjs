// node --test tests/ui
// Work modes: the run's mode, stages, the task board and meeting notes (ui/workmode.js).

import { test } from "node:test";
import assert from "node:assert/strict";

import {
  cleanNotes, initialWork, modeLabel, noteSections, reduceWork, reviewCopy, startBody, taskColumns,
} from "../../src/aicorp/ui/workmode.js";
import { cleanPrefs } from "../../src/aicorp/ui/prefs.js";

const ev = (type, payload) => ({ type, payload, seq: 1 });
const fold = (events) => events.reduce(reduceWork, initialWork());

test("run.mode sets mode and style; tasks never has a style", () => {
  assert.deepEqual([fold([]).mode, fold([]).style], ["project", "one_shot"]);
  const v = fold([ev("run.mode", { mode: "project", style: "versions" })]);
  assert.deepEqual([v.mode, v.style], ["project", "versions"]);
  const t = fold([ev("run.mode", { mode: "tasks", style: "versions" })]);
  assert.deepEqual([t.mode, t.style], ["tasks", "one_shot"]);
});

test("stages follow stage.started and stage.passed", () => {
  const w = fold([ev("stage.started", { index: 0, name: "Basic" }), ev("stage.passed", { index: 0 }),
    ev("stage.started", { index: 1, name: "Full" })]);
  assert.deepEqual([w.stage, w.stageName, w.passed], [1, "Full", [0]]);
});

test("task board mirrors runtime/tasks.task_board", () => {
  const base = [
    ev("task.added", { task_id: "T1", title: "slugify", spec: "s", acceptance_criteria: ["c"] }),
    ev("task.added", { task_id: "T2", title: "count", spec: "s", acceptance_criteria: [] }),
    ev("task.assigned", { task_id: "T1", agent_id: "A", agent_name: "builder-1" }),
    ev("task.done", { task_id: "T1", commit: "c1" }),
  ];
  let w = fold(base);
  assert.deepEqual(w.tasks.map((t) => t.status), ["testing", "todo"]);
  w = reduceWork(w, ev("task.verdict", { task_id: "T1", passed: false, failures: ["boom"] }));
  assert.equal(w.tasks[0].status, "assigned");
  assert.deepEqual([w.tasks[0].attempts, w.tasks[0].failures], [1, ["boom"]]);
  w = reduceWork(w, ev("task.done", { task_id: "T1", commit: "c2" }));
  w = reduceWork(w, ev("task.verdict", { task_id: "T1", passed: true }));
  w = reduceWork(w, ev("task.failed", { task_id: "T1" })); // final states never change
  assert.equal(w.tasks[0].status, "passed");
  w = reduceWork(w, ev("task.failed", { task_id: "T2" }));
  const cols = taskColumns(w);
  assert.deepEqual([cols.passed.length, cols.failed.length, cols.todo.length], [1, 1, 0]);
  assert.equal(w.tasks[0].assignee, "builder-1");
});

test("reduceWork never mutates its input", () => {
  const a = fold([ev("task.added", { task_id: "T1", title: "x" })]);
  const before = JSON.stringify(a);
  reduceWork(a, ev("task.assigned", { task_id: "T1", agent_name: "b" }));
  assert.equal(JSON.stringify(a), before);
});

test("meeting notes: four headings, old plain decisions still readable", () => {
  const w = fold([ev("meeting.decision", { meeting_id: "M", decision: "x",
    notes: { decided: ["Ship v1"], who: ["ana: api"], cut: [], risks: ["dates"] } })]);
  assert.deepEqual(noteSections(w.notes.M), [["Decided", ["Ship v1"]], ["Who", ["ana: api"]], ["Risks", ["dates"]]]);
  assert.deepEqual(cleanNotes(null, "Proceed."), { decided: ["Proceed."], who: [], cut: [], risks: [] });
});

test("start body carries the prompt bar's choices", () => {
  assert.deepEqual(startBody("g", "", "project", "one_shot"), { goal: "g" });
  assert.deepEqual(startBody("g", "auto", "project", "versions"), { goal: "g", template: "auto", mode: "project", style: "versions" });
  assert.deepEqual(startBody("g", "", "tasks", "versions"), { goal: "g", mode: "tasks" });
});

test("review dialog copy", () => {
  const v = reviewCopy({ kind: "version_review", payload: { index: 0, total: 3, name: "Basic", next_name: "Standard", summary: "built" } });
  assert.equal(v.title, "Version 1 of 3 (Basic) is ready");
  assert.equal(v.next, "Build version 2: Standard");
  const t = reviewCopy({ kind: "tasks_review", payload: { passed: 1, failed: 2, tasks: [] } });
  assert.equal(t.title, "1 task done, 2 failed");
  assert.equal(reviewCopy({ kind: "meeting", payload: {} }), null);
  assert.equal(modeLabel("project", "versions"), "Project · versions");
});

test("prefs keep the work choices and reject junk", () => {
  assert.deepEqual([cleanPrefs({}).workMode, cleanPrefs({}).workStyle], ["project", "one_shot"]);
  const p = cleanPrefs({ workMode: "tasks", workStyle: "versions" });
  assert.deepEqual([p.workMode, p.workStyle], ["tasks", "versions"]);
  const bad = cleanPrefs({ workMode: "chaos", workStyle: 3 });
  assert.deepEqual([bad.workMode, bad.workStyle], ["project", "one_shot"]);
});
