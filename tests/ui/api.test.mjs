// api.js: replay reads EVERY event, paging by after_seq (V4 review: no silent 5000 cut).
import { test } from "node:test";
import assert from "node:assert/strict";

import { api, EVENTS_PAGE } from "../../src/aicorp/ui/api.js";

test("events() pages through a run longer than one page", async () => {
  const total = EVENTS_PAGE * 2 + 7;
  const urls = [];
  const saved = globalThis.fetch;
  globalThis.fetch = async (url) => {
    urls.push(url);
    const q = new URL(url, "http://127.0.0.1");
    const after = Number(q.searchParams.get("after_seq"));
    const limit = Number(q.searchParams.get("limit"));
    const page = [];
    for (let s = after + 1; s <= Math.min(total, after + limit); s++) page.push({ seq: s });
    return { ok: true, status: 200, json: async () => page };
  };
  try {
    const events = await api.events("R1");
    assert.equal(events.length, total);
    assert.deepEqual(events.map((e) => e.seq), Array.from({ length: total }, (_, i) => i + 1));
    assert.equal(urls.length, 3);
  } finally {
    globalThis.fetch = saved;
  }
});

test("every POST sends a JSON body (the server refuses anything else)", async () => {
  const seen = [];
  const saved = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    seen.push(init);
    return { ok: true, status: 202, json: async () => ({}) };
  };
  try {
    await api.startRun("goal", null);
    await api.approve("R1", true, "");
    await api.say("R1", { skip: true });
    await api.kill("R1", "why");
  } finally {
    globalThis.fetch = saved;
  }
  for (const init of seen) {
    assert.equal(init.method, "POST");
    assert.equal(init.headers["Content-Type"], "application/json");
    assert.equal(typeof init.body, "string");
  }
});
