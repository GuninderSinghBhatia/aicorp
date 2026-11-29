// node --test tests/ui : pure helpers of the office UI.

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { foldAll, view } from "../../src/aicorp/ui/state.js";
import {
  EVENT_TYPES, buildOrgTree, clampFrame, costRows, esc, focusMeeting, linesToSpeak, nameOf,
  parseRoute, recentBubbles, seatingPlan, statusLabel, streamUrl, usd,
} from "../../src/aicorp/ui/office.js";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const load = (name) => JSON.parse(readFileSync(join(root, "tests", "fixtures", `${name}.events.json`), "utf8"));

test("EVENT_TYPES lists every EventType of models/events.py", () => {
  const src = readFileSync(join(root, "src", "aicorp", "models", "events.py"), "utf8");
  const enumBody = src.slice(src.indexOf("class EventType"));
  const py = [...enumBody.matchAll(/^\s+[A-Z_]+\s*=\s*"([a-z_.]+)"/gm)].map((m) => m[1]);
  assert.ok(py.length > 30);
  assert.deepEqual([...EVENT_TYPES].sort(), [...new Set(py)].sort());
});

test("buildOrgTree: roots and children in hire order, unknown parent becomes a root", () => {
  const s = view(foldAll(load("v4_shortener")));
  const tree = buildOrgTree(s.agents);
  assert.deepEqual(tree.map((n) => n.agent.name), ["ceo", "tester", "hr"]);
  assert.deepEqual(tree[0].children.map((n) => n.agent.name), ["planner", "builder", "fixer"]);
  assert.deepEqual(tree[0].children[1].children.map((n) => n.agent.name), ["intern1"]);
  const orphan = buildOrgTree({ x: { id: "x", parent_id: "gone" }, y: { id: "y", parent_id: "y" } });
  assert.deepEqual(orphan.map((n) => n.agent.id), ["x", "y"]);
});

test("seatingPlan: leadership first, protected agents in the annex", () => {
  const s = view(foldAll(load("v4_content")));
  const { teams, annex } = seatingPlan(s.agents);
  assert.deepEqual(teams.map((t) => t.team), ["leadership", "content"]);
  assert.deepEqual(teams[1].agents.map((a) => a.name), ["script_writer", "video_editor", "social_manager"]);
  assert.deepEqual(annex.map((a) => a.name), ["tester", "hr"]);
  const noLead = seatingPlan({ a: { id: "a", team: "eng" }, b: { id: "b", team: "leadership" } });
  assert.deepEqual(noLead.teams.map((t) => t.team), ["leadership", "eng"]);
});

test("recentBubbles: latest memo per sender within the window", () => {
  const s = foldAll(load("v4_todo_meeting"));
  const all = recentBubbles(s, 1e9);
  assert.equal(all.owner.subject.startsWith("Deliver:"), true);
  assert.equal(Object.keys(recentBubbles(s, 0)).length, 0);
  const tester = Object.values(s.agents).find((a) => a.name === "tester");
  assert.equal(recentBubbles(s, 5)[tester.id].subject, "Test verdict (attempt 1): PASSED");
});

test("focusMeeting and linesToSpeak", () => {
  const events = load("v4_todo_meeting");
  const iSeat = events.findIndex((e) => e.type === "human.interrupt" && e.payload.kind === "meeting");
  const atSeat = foldAll(events.slice(0, iSeat + 1));
  const m = focusMeeting(atSeat);
  assert.equal(m.id, atSeat.pending.payload.meeting_id);
  assert.equal(m.open, true);
  const end = foldAll(events);
  assert.equal(focusMeeting(end).trigger, "before_delivery");
  assert.equal(focusMeeting(foldAll([])), null);
  const lines = linesToSpeak(end, 0);
  assert.equal(lines.length, 20); // 21 lines minus the owner's
  assert.ok(lines.every((l) => l.speaker !== "owner"));
  assert.ok(lines.every((l, i) => i === 0 || lines[i - 1].seq < l.seq));
  assert.equal(linesToSpeak(end, end.last_seq).length, 0);
});

test("costRows, usd, statusLabel, nameOf", () => {
  const s = view(foldAll(load("v4_shortener")));
  const c = costRows(s);
  assert.equal(c.rows.length, 7);
  assert.ok(Math.abs(c.ratio - s.spent_usd / 0.5) < 1e-12);
  assert.equal(usd(0.0123456), "$0.0123");
  assert.equal(usd(12.5), "$12.50");
  assert.equal(usd(undefined), "$0.0000");
  assert.equal(statusLabel("awaiting_approval"), "Needs your approval");
  assert.equal(statusLabel("running", true), "Stopping");
  assert.equal(statusLabel("halted", true), "Halted");
  assert.equal(nameOf(s, "owner"), "You");
  assert.equal(nameOf(s, "system"), "System");
  assert.equal(nameOf(s, Object.keys(s.agents)[0]), "ceo");
});

test("routes, urls, escaping, frame clamp", () => {
  assert.deepEqual(parseRoute("?replay=R1"), { mode: "replay", runId: "R1" });
  assert.deepEqual(parseRoute("?run=R2"), { mode: "live", runId: "R2" });
  assert.deepEqual(parseRoute(""), { mode: "lobby", runId: null }); // the office, no run open
  assert.equal(streamUrl("a/b", 42), "/api/runs/a%2Fb/stream?after_seq=42");
  assert.equal(esc(`<b a="1">'&`), "&lt;b a=&quot;1&quot;&gt;&#39;&amp;");
  assert.equal(esc(null), "");
  assert.equal(clampFrame(-3, 10), 0);
  assert.equal(clampFrame(99, 10), 10);
  assert.equal(clampFrame(NaN, 10), 0);
});

test("ui files never ask the API for run state (org, memos, snapshot)", () => {
  for (const f of ["app.js", "api.js", "live.js", "office.js", "state.js"]) {
    const src = readFileSync(join(root, "src", "aicorp", "ui", f), "utf8");
    assert.doesNotMatch(src, /\/(org|memos|snapshot)\b["'`?]/, f);
  }
});
