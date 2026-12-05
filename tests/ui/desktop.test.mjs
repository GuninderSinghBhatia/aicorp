// desktop.js: what the office offers differently inside the desktop app.
import { test } from "node:test";
import assert from "node:assert/strict";

import { runActions, signInOpenOrder } from "../../src/aicorp/ui/desktop.js";

test("an interrupted run in the desktop app offers resume and open-folder", () => {
  const acts = runActions({ interrupted: true }, true);
  assert.ok(acts.includes("resume"));
  assert.ok(acts.includes("open-folder"));
});

test("a normal run in the browser offers neither", () => {
  assert.deepEqual(runActions({ interrupted: false }, false), []);
});

test("resume shows whenever a run is interrupted, desktop or not", () => {
  assert.deepEqual(runActions({ interrupted: true }, false), ["resume"]);
});

test("open-folder is desktop only", () => {
  assert.deepEqual(runActions({ interrupted: false }, true), ["open-folder"]);
  assert.deepEqual(runActions({}, true), ["open-folder"]);
});

test("sign-in opens the URL first in the desktop app, a blank tab first in a browser", () => {
  assert.equal(signInOpenOrder(true), "url-first");
  assert.equal(signInOpenOrder(false), "blank-first");
});
