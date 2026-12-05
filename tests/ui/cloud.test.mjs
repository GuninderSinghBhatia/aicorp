// node --test tests/ui
// Cloud mode notice (ui/cloud.js).

import { test } from "node:test";
import assert from "node:assert/strict";

import { CLOUD_LINE, KEY_LINE, NO_WORKERS_LINE, cloudNotice, isCloud, requestId } from "../../src/aicorp/ui/cloud.js";

test("desktop servers show no cloud notice", () => {
  assert.deepEqual(cloudNotice({ mode: "desktop" }), []);
  assert.deepEqual(cloudNotice(null), []);
  assert.equal(isCloud({ ok: true }), false);
});

test("cloud mode says runs keep going, and what is missing", () => {
  assert.deepEqual(cloudNotice({ mode: "cloud", workers: 2, api_key: true }), [CLOUD_LINE]);
  assert.deepEqual(cloudNotice({ mode: "cloud", workers: 0, api_key: false }),
    [CLOUD_LINE, KEY_LINE, NO_WORKERS_LINE]);
  assert.equal(CLOUD_LINE, "Cloud mode: projects keep running on the workers when you close this page.");
  assert.equal(KEY_LINE, "Cloud runs need an Anthropic API key (ANTHROPIC_API_KEY in .env).");
});

test("request ids are unique and fit the API's pattern", () => {
  const a = requestId(), b = requestId();
  assert.notEqual(a, b);
  assert.match(a, /^[A-Za-z0-9._:-]{1,64}$/);
});
