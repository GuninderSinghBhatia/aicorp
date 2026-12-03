// node --test tests/ui
// Folds every recorded fixture with the UI reducer and checks facts read off the fixtures
// by hand, plus the activity rules on a hand-made sequence (docs/event-stream.md 3).

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { ACTIVITY_WINDOW, foldAll, initialState, reduce, view } from "../../src/aicorp/ui/state.js";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const load = (name) => JSON.parse(readFileSync(join(root, "tests", "fixtures", `${name}.events.json`), "utf8"));
const FIXTURES = ["v4_todo_meeting", "v4_content", "v4_shortener", "v4_killed"];

const names = (s) => Object.values(s.agents).map((a) => `${a.name}:${a.role}`);
const byName = (s, n) => Object.values(s.agents).find((a) => a.name === n);
const close = (a, b) => assert.ok(Math.abs(a - b) <= 1e-9, `${a} != ${b}`);

const SNAPSHOT_KEYS = [
  "run_id", "goal", "template", "status", "failure_reason", "cap_usd", "spent_usd", "killed",
  "hiring_frozen", "proposal", "pending", "agents", "memos", "meetings", "artifacts", "verdict",
  "backup", "tasks",
  "last_seq", "event_count",
];
const TASK_KEYS = ["id", "seq", "title", "owner_id", "created_by", "status", "note", "updated_seq"];
const AGENT_KEYS = [
  "id", "name", "role", "team", "parent_id", "reports_to", "protected", "budget_usd", "spent_usd",
  "status", "unread", "last_active_seq", "blocked_seq", "activity",
];
const MEMO_KEYS = ["id", "seq", "kind", "from_id", "to_id", "subject", "body", "artifact_refs", "thread_id", "read"];
const TRANSCRIPT_KEYS = ["seq", "round", "speaker", "text"];
const PENDING_KEYS = ["kind", "seq", "payload"];
const MEETING_KEYS = ["id", "seq", "trigger", "agenda", "participant_names", "max_rounds", "transcript", "decision", "owner_input", "open"];

test("initialState has CompanySnapshot's keys and defaults", () => {
  const s = initialState();
  assert.deepEqual(Object.keys(s), SNAPSHOT_KEYS);
  assert.equal(s.status, "planning");
  assert.equal(s.pending, null);
  assert.deepEqual(s.agents, {});
  assert.equal(s.event_count, 0);
});

for (const name of FIXTURES) {
  test(`${name}: generic invariants`, () => {
    const events = load(name);
    const s = view(foldAll(events));
    assert.deepEqual(Object.keys(s), SNAPSHOT_KEYS);
    assert.equal(s.event_count, events.length);
    assert.equal(s.last_seq, events[events.length - 1].seq);
    assert.equal(s.run_id, events[0].run_id);
    for (const a of Object.values(s.agents)) assert.deepEqual(Object.keys(a), AGENT_KEYS);
    for (const m of s.memos) assert.deepEqual(Object.keys(m), MEMO_KEYS);
    for (const t of s.tasks) assert.deepEqual(Object.keys(t), TASK_KEYS);
    for (const m of s.meetings) {
      assert.deepEqual(Object.keys(m), MEETING_KEYS);
      for (const l of m.transcript) assert.deepEqual(Object.keys(l), TRANSCRIPT_KEYS);
    }
    // key order of every prefix (the integration test compares JSON text order too)
    let st = initialState();
    for (const e of events) {
      st = reduce(st, e);
      assert.deepEqual(Object.keys(st), SNAPSHOT_KEYS);
      if (st.pending) assert.deepEqual(Object.keys(st.pending), PENDING_KEYS);
    }
    // money: run total equals the seq-ordered sum of budget.charged usd
    let sum = 0;
    for (const e of events) if (e.type === "budget.charged") sum += e.payload.usd;
    close(s.spent_usd, sum);
    const perAgent = Object.values(s.agents).reduce((t, a) => t + a.spent_usd, 0);
    close(perAgent, sum); // every charge in these fixtures is billed to a hired agent
    // ended run: nobody shows as working
    for (const a of Object.values(s.agents)) assert.ok(a.activity === "idle" || a.activity === "retired");
    // JSON round-trip (what the integration test compares) keeps everything
    assert.deepEqual(JSON.parse(JSON.stringify(s)), s);
  });

  test(`${name}: reduce never mutates earlier states`, () => {
    const events = load(name);
    const states = [initialState()];
    const frozen = [JSON.stringify(states[0])];
    for (const e of events) {
      states.push(reduce(states[states.length - 1], e));
      frozen.push(JSON.stringify(states[states.length - 1]));
    }
    states.forEach((st, i) => assert.equal(JSON.stringify(st), frozen[i], `state ${i} changed`));
    const k = Math.min(10, events.length - 1);
    assert.deepEqual(foldAll(events.slice(0, k)), states[k]);
  });
}

test("v4_todo_meeting: finished run with three meetings and the owner's line", () => {
  const s = view(foldAll(load("v4_todo_meeting")));
  assert.equal(s.status, "finished");
  assert.equal(s.failure_reason, null);
  assert.equal(s.pending, null);
  assert.equal(s.killed, false);
  assert.equal(s.hiring_frozen, false);
  assert.equal(s.goal, "Build a CLI todo app in Python with add, list, done");
  assert.equal(s.template, "code_company");
  assert.deepEqual(names(s), ["ceo:ceo", "planner:planner", "builder:builder", "fixer:fixer", "tester:tester", "hr:hr"]);
  assert.equal(byName(s, "tester").protected, true);
  assert.equal(byName(s, "hr").protected, true);
  assert.equal(byName(s, "planner").parent_id, byName(s, "ceo").id);
  assert.equal(byName(s, "fixer").status, "idle");
  assert.equal(byName(s, "planner").status, "idle");

  assert.equal(s.memos.length, 8);
  assert.deepEqual(s.memos.map((m) => m.read), [true, true, true, true, true, true, true, false]);
  assert.equal(s.memos[0].from_id, "owner");
  assert.equal(s.memos[1].from_id, "system");
  assert.equal(byName(s, "ceo").unread, 1);
  assert.equal(byName(s, "builder").unread, 0);

  assert.equal(s.meetings.length, 3);
  assert.deepEqual(s.meetings.map((m) => m.trigger), ["after_planning", "first_build", "before_delivery"]);
  assert.ok(s.meetings.every((m) => !m.open && m.decision));
  const kickoff = s.meetings[0];
  assert.deepEqual(kickoff.participant_names, ["ceo", "planner", "builder", "fixer"]);
  assert.equal(kickoff.max_rounds, 2);
  assert.equal(kickoff.transcript.length, 9);
  assert.deepEqual(kickoff.transcript[4], {
    seq: 35, round: 1, speaker: "owner", text: "Keep it standard-library only and make done idempotent.",
  });
  assert.deepEqual(kickoff.owner_input, ["Keep it standard-library only and make done idempotent."]);
  assert.deepEqual(s.meetings[1].owner_input, []);
  assert.equal(s.meetings[1].transcript.length, 6);
  assert.equal(s.meetings[2].transcript.length, 6);

  assert.deepEqual(Object.keys(s.artifacts), ["acceptance_tests/test_acceptance_todo_cli.py", "SPEC.md", "todo.py", "test_todo.py"]);
  assert.equal(s.verdict.passed, true);
  assert.equal(s.verdict.kind, "code");
  assert.deepEqual(s.proposal.roles.map((r) => r.name), ["planner", "builder", "fixer"]);
});

test("v4_content: auto template resolves to content_studio, rubric verdict", () => {
  const s = view(foldAll(load("v4_content")));
  assert.equal(s.status, "finished");
  assert.equal(s.template, "content_studio");
  assert.equal(s.cap_usd, 2);
  assert.deepEqual(names(s), [
    "ceo:ceo", "script_writer:script_writer", "video_editor:video_editor",
    "social_manager:social_manager", "tester:tester", "hr:hr",
  ]);
  assert.equal(s.memos.length, 10);
  assert.equal(s.memos.filter((m) => !m.read).length, 1);
  assert.equal(s.memos[9].read, false);
  assert.equal(s.meetings.length, 2);
  assert.deepEqual(s.meetings.map((m) => m.trigger), ["after_planning", "before_delivery"]);
  assert.equal(s.verdict.kind, "rubric");
  assert.equal(s.verdict.passed, true);
  assert.equal(s.proposal.rubric.length, 6);
  assert.equal(Object.keys(s.artifacts).length, 5);
});

test("v4_shortener: hiring freeze, a denied hire and a grandchild agent", () => {
  const events = load("v4_shortener");
  const s = view(foldAll(events));
  assert.equal(s.status, "finished");
  assert.equal(s.hiring_frozen, true);
  assert.equal(s.cap_usd, 0.5);
  assert.deepEqual(names(s), [
    "ceo:ceo", "planner:planner", "builder:builder", "fixer:fixer", "tester:tester", "hr:hr", "intern1:intern",
  ]);
  const builder = byName(s, "builder");
  assert.equal(byName(s, "intern1").parent_id, builder.id);
  assert.equal(builder.blocked_seq, 845); // tool.denied: hire under the freeze
  assert.equal(builder.budget_usd, 0.12); // budget.allocated: 0.15 -> 0.12 carve-out for intern1
  assert.equal(s.memos.length, 11);
  assert.deepEqual(s.memos.map((m) => m.read), [...Array(10).fill(true), false]);
  assert.equal(s.meetings.length, 0);
  // SPEC.md written twice: one key, the later artifact id
  const specWrites = events.filter((e) => e.type === "artifact.written" && e.payload.path === "SPEC.md");
  assert.equal(specWrites.length, 2);
  assert.equal(s.artifacts["SPEC.md"], specWrites[1].payload.artifact_id);
  assert.equal(Object.keys(s.artifacts).length, 4);
  // just before the freeze event the flag is still off
  const iFreeze = events.findIndex((e) => e.type === "freeze.on");
  assert.equal(foldAll(events.slice(0, iFreeze)).hiring_frozen, false);
  assert.equal(foldAll(events.slice(0, iFreeze + 1)).hiring_frozen, true);
});

test("v4_killed: killed flag, halted status, pending cleared", () => {
  const events = load("v4_killed");
  const s = view(foldAll(events));
  assert.equal(s.killed, true);
  assert.equal(s.status, "halted");
  assert.equal(s.failure_reason, "killswitch");
  assert.equal(s.pending, null);
  assert.deepEqual(names(s), ["ceo:ceo"]);
  close(s.spent_usd, 0.002);
  // while the approval waits: awaiting_approval with the pending interrupt
  const mid = foldAll(events.slice(0, 6));
  assert.equal(mid.status, "awaiting_approval");
  assert.equal(mid.pending.kind, "org_approval");
  assert.equal(mid.pending.seq, 580);
  assert.equal(mid.killed, false);
  assert.equal(foldAll(events.slice(0, 7)).killed, true);
  assert.equal(foldAll(events.slice(0, 7)).status, "awaiting_approval");
});

// ------------------------------------------------------------ hand-made sequences

let seq = 0;
const ev = (type, extra = {}) => ({
  seq: ++seq, id: `E${seq}`, ts: "2026-11-17T00:00:00Z", company_id: "C", run_id: "R",
  type, actor_id: "system", target_id: null, payload: {}, tokens_in: 0, tokens_out: 0,
  cost_usd: 0, parent_event_id: null, ...extra,
});
const hire = (id, name, extra = {}) => ev("agent.hired", {
  target_id: id,
  payload: { name, role: name, team: "eng", parent_id: null, reports_to: "owner", budget_usd: 1, protected: false, ...extra },
});

test("activity rules: working, blocked, idle by window, idle status, retired, ended run", () => {
  seq = 0;
  const evs = [
    ev("run.started", { payload: { goal: "g", template: "t", budget_usd: 1 } }),
    hire("a", "worker"), hire("b", "blocked"), hire("c", "quiet"), hire("d", "napper"), hire("e", "gone"),
    ev("llm.call", { actor_id: "a" }),
    ev("llm.call", { actor_id: "b" }),
    ev("tool.denied", { actor_id: "b", payload: { tool: "hire", reason: "frozen" } }),
    ev("llm.call", { actor_id: "d" }),
    ev("agent.idle", { target_id: "d" }),
    ev("llm.call", { actor_id: "e" }),
    ev("agent.retired", { target_id: "e" }),
    ev("agent.idle", { target_id: "zzz" }), // unknown id: ignored
  ];
  let s = foldAll(evs);
  let v = view(s);
  assert.equal(v.agents.a.activity, "working");
  assert.equal(v.agents.b.activity, "blocked");
  assert.equal(v.agents.c.activity, "idle"); // never active
  assert.equal(v.agents.d.activity, "idle"); // status idle
  assert.equal(v.agents.e.activity, "retired");
  assert.equal(Object.keys(v.agents).length, 5);
  // view does not touch the reducer state
  assert.equal(s.agents.a.activity, "idle");

  // b acts again after being blocked -> working; a falls out of the window -> idle
  s = reduce(s, ev("tool.call", { actor_id: "b" }));
  const aSeq = s.agents.a.last_active_seq;
  while (s.last_seq - aSeq <= ACTIVITY_WINDOW) s = reduce(s, ev("hr.report"));
  v = view(s);
  assert.equal(s.last_seq - aSeq, ACTIVITY_WINDOW + 1);
  assert.equal(v.agents.a.activity, "idle");
  assert.equal(v.agents.b.activity, "working"); // acted after the denial, still in the window
  const edge = view({ ...s, last_seq: aSeq + ACTIVITY_WINDOW });
  assert.equal(edge.agents.a.activity, "working"); // exactly at the window: still working

  // budget.exceeded scope agent blocks; scope company does not
  s = reduce(s, ev("llm.call", { actor_id: "c" }));
  s = reduce(s, ev("budget.exceeded", { target_id: "c", payload: { scope: "company", agent_id: "c" } }));
  assert.equal(view(s).agents.c.activity, "working");
  s = reduce(s, ev("budget.exceeded", { target_id: "c", payload: { scope: "agent", agent_id: "c" } }));
  assert.equal(view(s).agents.c.activity, "blocked");

  // reactivated -> active again
  s = reduce(s, ev("agent.reactivated", { target_id: "d" }));
  assert.equal(s.agents.d.status, "active");

  // a working agent shows idle once the run ends
  s = reduce(s, ev("llm.call", { actor_id: "a" }));
  assert.equal(view(s).agents.a.activity, "working");
  s = reduce(s, ev("run.failed", { payload: { status: "boom", reason: "crash" } }));
  assert.equal(s.status, "failed"); // anything but "halted" -> failed
  assert.equal(s.failure_reason, "crash");
  assert.equal(view(s).agents.a.activity, "idle");
  assert.equal(view(s).agents.e.activity, "retired");
});

test("money, memos and meetings on a hand-made sequence", () => {
  seq = 100;
  let s = foldAll([
    ev("run.started", { payload: { goal: "g", template: "t", budget_usd: 1 } }),
    hire("a", "alice"), hire("b", "bob"),
    ev("budget.charged", { actor_id: "a", payload: { usd: 0.1 } }),
    ev("budget.charged", { actor_id: "a", payload: { usd: 0.2 } }),
    ev("budget.charged", { actor_id: "system", payload: { usd: 0.05 } }), // run total only
    ev("memo.sent", { actor_id: "a", target_id: "b", payload: { memo_id: "m1", kind: "task", subject: "do it", body: "x" } }),
    ev("memo.sent", { actor_id: "a", target_id: "b", payload: { memo_id: "m2", kind: "task", subject: "again" } }),
    ev("memo.sent", { actor_id: "b", target_id: "owner", payload: { memo_id: "m3", kind: "status", subject: "hi" } }),
    ev("memo.read", { actor_id: "b", target_id: "m1" }),
    ev("memo.read", { actor_id: "b", target_id: "m1" }), // already read: no double decrement
    ev("memo.read", { actor_id: "x", target_id: "nope" }), // unknown memo
  ]);
  assert.equal(s.spent_usd, 0.1 + 0.2 + 0.05); // same float as Python's seq-ordered +=
  assert.equal(s.agents.a.spent_usd, 0.1 + 0.2);
  assert.equal(s.agents.b.spent_usd, 0);
  assert.equal(s.agents.b.unread, 1);
  assert.deepEqual(s.memos.map((m) => m.read), [true, false, false]);
  assert.deepEqual(s.memos[1].artifact_refs, []);
  assert.equal(s.memos[1].body, "");
  assert.equal(s.memos[1].thread_id, null);
  assert.equal(s.memos[2].to_id, "owner");

  const start = ev("meeting.started", { actor_id: "a", payload: { trigger: "after_planning", agenda: "kickoff", participant_names: ["alice", "bob"], max_rounds: 2 } });
  s = reduce(s, start);
  s = reduce(s, ev("human.interrupt", { target_id: "owner", payload: { kind: "meeting", meeting_id: start.id, round: 1 } }));
  assert.equal(s.pending.kind, "meeting");
  assert.equal(s.status, "planning"); // meeting interrupts do not change status
  s = reduce(s, ev("meeting.message", { payload: { meeting_id: start.id, round: 1, speaker: "alice", text: "hello" } }));
  s = reduce(s, ev("meeting.message", { payload: { meeting_id: "other", round: 1, speaker: "bob", text: "lost" } }));
  s = reduce(s, ev("human.reply", { actor_id: "owner", payload: { kind: "meeting", say: "ok" } }));
  assert.equal(s.pending, null);
  assert.equal(s.meetings[0].open, true);
  assert.equal(s.meetings[0].transcript.length, 1);
  s = reduce(s, ev("meeting.decision", { payload: { meeting_id: start.id, decision: "go", owner_input: ["ok"] } }));
  assert.equal(s.meetings[0].open, false);
  assert.equal(s.meetings[0].decision, "go");
  assert.deepEqual(s.meetings[0].owner_input, ["ok"]);

  s = reduce(s, ev("freeze.on", { payload: { reason: "r" } }));
  assert.equal(s.hiring_frozen, true);
  s = reduce(s, ev("freeze.off", { payload: { reason: "r" } }));
  assert.equal(s.hiring_frozen, false);
  s = reduce(s, ev("org.approved", { actor_id: "owner", payload: { roles: [] } }));
  assert.equal(s.status, "running");
  assert.deepEqual(s.proposal, { roles: [] });
  s = reduce(s, ev("run.finished", { payload: { reason: null } }));
  assert.equal(s.status, "finished");
});

test("edge cases: missing keys, no seq, re-hire in place, reparent, rejected run", () => {
  seq = 500;
  let s = foldAll([
    ev("run.started", { payload: {} }),
    hire("a", "alice"), hire("b", "bob"),
    ev("agent.hired", { target_id: null, payload: { name: "ghost" } }), // no target: ignored
    ev("agent.hired", { target_id: "c", payload: {} }), // every key missing: defaults
  ]);
  assert.equal(s.goal, "");
  assert.equal(s.template, "");
  assert.equal(s.cap_usd, 0);
  assert.deepEqual(Object.keys(s.agents), ["a", "b", "c"]);
  assert.deepEqual(
    { ...s.agents.c },
    { id: "c", name: "", role: "", team: "", parent_id: null, reports_to: "", protected: false, budget_usd: 0,
      spent_usd: 0, status: "active", unread: 0, last_active_seq: 0, blocked_seq: 0, activity: "idle" },
  );
  assert.equal(s.event_count, 5);

  // re-hire of a known id replaces it but keeps its key position
  s = reduce(s, hire("a", "alice2", { budget_usd: 3 }));
  assert.deepEqual(Object.keys(s.agents), ["a", "b", "c"]);
  assert.equal(s.agents.a.name, "alice2");
  assert.equal(s.agents.a.budget_usd, 3);

  s = reduce(s, ev("budget.allocated", { target_id: "b", payload: { old: 1, new: 0.4 } }));
  s = reduce(s, ev("budget.allocated", { target_id: "nobody", payload: { new: 9 } }));
  assert.equal(s.agents.b.budget_usd, 0.4);
  s = reduce(s, ev("agent.reparented", { target_id: "c", payload: { new_parent_id: "a", reports_to: "a" } }));
  assert.equal(s.agents.c.parent_id, "a");
  assert.equal(s.agents.c.reports_to, "a");
  s = reduce(s, ev("agent.reparented", { target_id: "c", payload: {} }));
  assert.equal(s.agents.c.parent_id, null);
  assert.equal(s.agents.c.reports_to, "");

  // an event without seq counts as seq 0
  const noSeq = ev("hr.report");
  delete noSeq.seq;
  s = reduce(s, noSeq);
  assert.equal(s.last_seq, 0);

  // memo with missing keys; memo.read acts on the first memo with that id
  s = reduce(s, ev("memo.sent", { actor_id: "a", target_id: "b", payload: { memo_id: "m" } }));
  s = reduce(s, ev("memo.sent", { actor_id: "a", target_id: "b", payload: { memo_id: "m", subject: "dup" } }));
  s = reduce(s, ev("memo.read", { actor_id: "b", target_id: "m" }));
  assert.deepEqual(s.memos.map((m) => m.read), [true, false]);
  assert.equal(s.agents.b.unread, 1);
  assert.equal(s.memos[0].kind, "");
  assert.equal(s.memos[0].subject, "");

  // meeting with missing keys; messages for unknown meetings ignored
  const ms = ev("meeting.started", { payload: {} });
  s = reduce(s, ms);
  const msg = ev("meeting.message", { payload: { meeting_id: ms.id } });
  s = reduce(s, msg);
  s = reduce(s, ev("meeting.message", { payload: { meeting_id: "unknown", text: "lost" } }));
  s = reduce(s, ev("meeting.decision", { payload: { meeting_id: "unknown", decision: "x" } }));
  assert.equal(s.meetings[0].transcript.length, 1);
  assert.deepEqual(s.meetings[0].transcript[0], { seq: msg.seq, round: 0, speaker: "", text: "" });
  assert.equal(s.meetings[0].open, true);
  s = reduce(s, ev("meeting.decision", { payload: { meeting_id: ms.id } }));
  assert.equal(s.meetings[0].decision, null);
  assert.equal(s.meetings[0].owner_input, null);
  assert.equal(s.meetings[0].open, false);

  // org.rejected is not folded: the run stays awaiting_approval until run.failed
  s = reduce(s, ev("human.interrupt", { target_id: "owner", payload: { kind: "org_approval" } }));
  s = reduce(s, ev("human.reply", { actor_id: "owner", payload: { approved: false, note: "no" } }));
  s = reduce(s, ev("org.rejected", { actor_id: "owner", payload: { note: "no" } }));
  assert.equal(s.status, "awaiting_approval");
  assert.equal(s.pending, null);
  s = reduce(s, ev("run.failed", { payload: { status: "failed", reason: "rejected" } }));
  assert.equal(s.status, "failed");
  s = reduce(s, ev("run.failed", { payload: {} }));
  assert.equal(s.failure_reason, null);
});

test("GitHub backup: pushed links the repo, a later failure keeps the link", () => {
  const ev = (seq, type, payload) => ({ seq, type, run_id: "r", actor_id: "system", payload });
  let s = foldAll([ev(1, "backup.pushed", { repo: "todo-01m8y4", url: "https://github.com/acme/todo-01m8y4", reason: "progress", sha: "abc" })]);
  assert.deepEqual(s.backup, { ok: true, repo: "todo-01m8y4", url: "https://github.com/acme/todo-01m8y4", error: "" });
  s = reduce(s, ev(2, "backup.failed", { repo: "todo-01m8y4", reason: "run end", error: "GitHub POST -> 403: boom" }));
  assert.deepEqual(s.backup, { ok: false, repo: "todo-01m8y4", url: "https://github.com/acme/todo-01m8y4", error: "GitHub POST -> 403: boom" });
  assert.equal(foldAll([]).backup, null);
});
