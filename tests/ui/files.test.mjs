// node --test tests/ui : local workspace folders (docs/local-workspace.md) — file activity
// folded from workspace.changed / workspace.handed_back, its feed lines, and desk file tags.

import { test } from "node:test";
import assert from "node:assert/strict";

import { feedLevel, feedText, initialExtras, reduceExtras } from "../../src/aicorp/ui/feed.js";
import { fileTag } from "../../src/aicorp/ui/iso/scene.js";

let seq = 0;
const ev = (type, payload = {}, actor = "a1") =>
  ({ seq: ++seq, ts: "2026-12-04T10:00:00Z", type, actor_id: actor, target_id: null, payload });
const fold = (events, x = initialExtras()) => events.reduce(reduceExtras, x);
const names = { a1: "Ada", b2: "Bo" };
const name = (id) => names[id] || "System";

test("no folder activity yet", () => {
  assert.equal(initialExtras().files, null);
});

test("changes are logged with who made them; each agent's current file is its last write", () => {
  const x = fold([
    ev("workspace.changed", { sha: "1", root: "D:/p/todo", by: "Ada",
      changes: [{ action: "created", path: "todo.py" }, { action: "created", path: "tests/test_todo.py" }] }, "a1"),
    ev("workspace.changed", { sha: "2", by: "Bo", changes: [{ action: "edited", path: "README.md" }] }, "b2"),
    ev("workspace.changed", { sha: "3", by: "Ada", changes: [{ action: "deleted", path: "old.py" }] }, "a1"),
    ev("workspace.changed", { sha: "4", by: "aicorp", changes: [{ action: "created", path: "VERIFIED_REPORT.md" }] }, "system"),
  ]);
  assert.equal(x.files.root, "D:/p/todo");
  assert.equal(x.files.log.length, 5);
  assert.deepEqual(x.files.log[0], { action: "created", path: "todo.py", by: "a1", who: "Ada", ts: "2026-12-04T10:00:00Z" });
  // a delete does not become the current file; the system has no desk
  assert.deepEqual(x.files.current, { a1: "tests/test_todo.py", b2: "README.md" });
});

test("bad payloads are ignored, and the log is capped", () => {
  let x = fold([ev("workspace.changed", { changes: "nope" }), ev("workspace.changed", { changes: [null, { path: 5 }] })]);
  assert.deepEqual(x.files.log, []);
  const many = Array.from({ length: 300 }, (_, i) => ({ action: "created", path: `f${i}.txt` }));
  x = fold([ev("workspace.changed", { changes: many })], x);
  assert.equal(x.files.log.length, 200);
  assert.equal(x.files.log.at(-1).path, "f299.txt");
});

test("handing back records the branch", () => {
  const x = fold([ev("workspace.handed_back", { branch: "aicorp/todo-abc123", sha: "deadbeef", source: "D:/mine" }, "system")]);
  assert.equal(x.files.handedBack.branch, "aicorp/todo-abc123");
  assert.equal(x.files.handedBack.source, "D:/mine");
});

test("feed lines name the agent and the file", () => {
  const one = { type: "workspace.changed", actor: "a1", target: null, p: { by: "Ada", total: 1, changes: [{ action: "created", path: "app.py" }] } };
  assert.equal(feedText(one, name), "Ada created app.py");
  const many = { type: "workspace.changed", actor: "system", target: null, p: { by: "tester", total: 3, changes: [
    { action: "created", path: "a" }, { action: "created", path: "b" }, { action: "deleted", path: "c" }] } };
  assert.equal(feedText(many, name), "tester changed 3 files (created 2, deleted 1)");
  const back = { type: "workspace.handed_back", actor: "system", target: null, p: { branch: "aicorp/x" } };
  assert.equal(feedText(back, name), "Work handed back to your folder as branch aicorp/x");
  assert.equal(feedLevel(back), "good");
});

test("desk file tags stay short", () => {
  assert.equal(fileTag("src/app.py"), "src/app.py");
  assert.equal(fileTag("a/b/c/deep/main.rs"), "deep/main.rs");
  assert.equal(fileTag("very/long/folder/name/that/goes/on/a_really_long_file_name_here.py"), "a_really_lo…name_here.py");
  assert.equal(fileTag(""), "");
});

test("deletes waiting for the owner are folded, and cleared when decided", () => {
  let x = fold([
    ev("workspace.delete_held", { paths: ["old.py", "tests/t.py"], total: 2, by: "Ada" }, "a1"),
    ev("workspace.delete_held", { paths: ["old.py", 7], total: 1, by: "Bo" }, "b2"),
  ]);
  assert.deepEqual(x.files.waiting, ["tests/t.py", "old.py"]);
  x = fold([ev("workspace.delete_decided", { decision: "kept", paths: ["old.py"] }, "owner")], x);
  assert.deepEqual(x.files.waiting, ["tests/t.py"]);
  assert.equal(x.files.log.length, 0, "asking and deciding are not file changes");
});

test("an apply is remembered", () => {
  const x = fold([ev("workspace.applied", { target: "D:/p/game", sha: "abc", total: 3 }, "owner")]);
  assert.deepEqual(x.files.applied, { target: "D:/p/game", sha: "abc", total: 3, ts: "2026-12-04T10:00:00Z" });
});

test("feed lines for deletes and applies", () => {
  const item = (type, p, actor = "a1") => ({ type, p, actor });
  assert.equal(feedText(item("workspace.delete_held", { paths: ["old.py"], total: 1 }), name),
    "Ada wants to delete old.py: waiting for you (Files)");
  assert.equal(feedText(item("workspace.delete_held", { paths: ["a", "b"], total: 2, by: "Bo" }, "system"), name),
    "Bo wants to delete 2 files: waiting for you (Files)");
  assert.equal(feedText(item("workspace.delete_decided", { decision: "approved", paths: ["old.py"] }, "owner"), name),
    "You approved deleting old.py");
  assert.equal(feedText(item("workspace.delete_decided", { decision: "kept", paths: ["a", "b"], total: 2 }, "owner"), name),
    "You kept 2 files");
  assert.equal(feedText(item("workspace.applied", { target: "D:/p/game", total: 1 }, "owner"), name),
    "Applied 1 change to D:/p/game");
  assert.equal(feedLevel({ type: "workspace.delete_held", p: {} }), "warn");
  assert.equal(feedLevel({ type: "workspace.applied", p: {} }), "good");
});

test("feed lines survive the feed's own slimming of the event", () => {
  const x = fold([
    ev("workspace.changed", { sha: "1", by: "Ada", total: 2, root: "D:/p",
      changes: [{ action: "created", path: "a.py" }, { action: "deleted", path: "b.py" }] }, "a1"),
    ev("workspace.delete_held", { paths: ["old.py"], total: 1, by: "Ada" }, "a1"),
    ev("workspace.applied", { target: "D:/p/game", sha: "abc", total: 4, changes: [] }, "owner"),
  ]);
  const lines = x.feed.slice(-3).map((it) => feedText(it, name));
  assert.deepEqual(lines, [
    "Ada changed 2 files (created 1, deleted 1)",
    "Ada wants to delete old.py: waiting for you (Files)",
    "Applied 4 changes to D:/p/game",
  ]);
});
