// node --test tests/ui : the V7 sandbox and repo folding in feed.js (view extras).

import { test } from "node:test";
import assert from "node:assert/strict";

import { feedLevel, feedText, initialExtras, reduceExtras } from "../../src/aicorp/ui/feed.js";

let seq = 0;
const ev = (type, payload = {}, actor = "a1", ts = `2026-11-19T10:00:${String(++seq % 60).padStart(2, "0")}Z`) =>
  ({ seq, ts, type, actor_id: actor, target_id: null, payload });
const fold = (events, x = initialExtras()) => events.reduce(reduceExtras, x);

test("a shared sandbox starts and closes; the old count still works", () => {
  let x = fold([ev("sandbox.started", { kind: "docker" }, "system")]);
  assert.equal(x.sandboxes, 1);
  assert.equal(x.sandbox.shared.kind, "docker");
  x = fold([ev("sandbox.closed", { kind: "docker" }, "system")], x);
  assert.equal(x.sandboxes, 0);
  assert.equal(x.sandbox.shared.status, "destroyed");
});

test("per-agent sandboxes are tracked by owner, with billing and limit hits", () => {
  const x = fold([
    ev("sandbox.started", { kind: "docker", owner: "b1", limits: { cpus: 1, memory_mb: 512 } }, "system"),
    ev("sandbox.started", { kind: "docker", owner: "tester" }, "system"),
    ev("sandbox.charged", { seconds: 12.5, usd: 0.000125, owner: "b1" }, "b1"),
    ev("sandbox.charged", { seconds: 7.5, usd: 0.000075, owner: "b1" }, "b1"),
    ev("sandbox.limit_hit", { limit: "time", agent: "b1" }, "system"),
  ]);
  assert.equal(x.sandboxes, 2);
  const b1 = x.sandbox.b1;
  assert.equal(b1.limits.memory_mb, 512);
  assert.ok(Math.abs(b1.usd - 0.0002) < 1e-12);
  assert.equal(b1.seconds, 20);
  assert.deepEqual(b1.hits.map((h) => h.limit), ["time"]);
  assert.equal(x.sandbox.tester.status, "running");
});

test("destroying one owner's sandbox leaves the others running", () => {
  const x = fold([
    ev("sandbox.started", { kind: "docker", owner: "b1" }),
    ev("sandbox.started", { kind: "docker", owner: "f1" }),
    ev("sandbox.destroyed", { owner: "b1", kind: "docker", reason: "retired" }),
  ]);
  assert.equal(x.sandboxes, 1);
  assert.equal(x.sandbox.b1.status, "destroyed");
  assert.equal(x.sandbox.b1.reason, "retired");
  assert.equal(x.sandbox.f1.status, "running");
});

test("a subprocess sandbox is marked as not isolated", () => {
  const x = fold([ev("sandbox.started", { kind: "subprocess", isolated: false, owner: "b1" })]);
  assert.equal(x.sandbox.b1.isolated, false);
});

test("when the run ends every sandbox is destroyed", () => {
  const x = fold([
    ev("sandbox.started", { kind: "docker", owner: "b1" }),
    ev("run.finished", {}, "system"),
  ]);
  assert.equal(x.sandboxes, 0);
  assert.equal(x.sandbox.b1.status, "destroyed");
  assert.equal(x.sandbox.b1.reason, "run ended");
});

test("the repo flow: create, branch, push, pull request, merge, revoke", () => {
  const x = fold([
    ev("repo.created", { repo: "todo-app", url: "https://example.test/todo-app", private: true }, "ceo"),
    ev("repo.branch_created", { repo: "todo-app", branch: "feature/cli", sha: "aaa1111" }, "b1"),
    ev("repo.pushed", { repo: "todo-app", branch: "feature/cli", sha: "bbb2222", commits_in_run: 1, pushes_last_hour: 1 }, "b1"),
    ev("repo.pr_opened", { repo: "todo-app", pr: 1, branch: "feature/cli", head_sha: "bbb2222", title: "Add CLI" }, "b1"),
    ev("repo.merged", { repo: "todo-app", pr: 1, branch: "feature/cli", head_sha: "bbb2222", sha: "ccc3333" }, "ceo"),
    ev("repo.token_revoked", { repo: "todo-app", reason: "finished", backend: "local" }, "system"),
  ]);
  const r = x.repo;
  assert.equal(r.name, "todo-app");
  assert.equal(r.private, true);
  assert.equal(r.branches["feature/cli"].pushes, 1);
  assert.equal(r.branches["feature/cli"].sha, "bbb2222");
  assert.equal(r.commits, 1);
  assert.equal(r.prs[1].state, "merged");
  assert.equal(r.prs[1].title, "Add CLI");
  assert.equal(r.revoked.reason, "finished");
});

test("refusals are kept, newest last, and capped", () => {
  const events = Array.from({ length: 30 }, (_, i) => ev("repo.denied", { tool: "repo_merge", reason: `no approval ${i}` }, "ceo"));
  const x = fold(events);
  assert.equal(x.repo.denied.length, 20);
  assert.equal(x.repo.denied[19].reason, "no approval 29");
});

test("wrongly typed payload values fold as if missing, never throw", () => {
  const x = fold([
    ev("repo.created", { repo: 5, url: null, private: "x" }),
    ev("repo.pr_opened", { pr: "one", branch: 7 }),
    ev("sandbox.charged", { seconds: "lots", usd: NaN, owner: 3 }, "b1"),
  ]);
  assert.equal(x.repo.name, "");
  assert.equal(Object.keys(x.repo.prs).length, 1);
  assert.equal(x.sandbox.b1.usd, 0);
});

test("folding never mutates the earlier state", () => {
  const a = fold([ev("sandbox.started", { kind: "docker", owner: "b1" })]);
  const before = JSON.stringify(a);
  fold([ev("sandbox.destroyed", { owner: "b1" }), ev("repo.created", { repo: "x" })], a);
  assert.equal(JSON.stringify(a), before);
});

test("feed lines and levels for the new events", () => {
  const item = (type, p = {}) => ({ type, actor: "b1", p, ts: "" });
  assert.match(feedText(item("repo.merged", { pr: 3 }), (id) => id), /#3 merged/);
  assert.equal(feedLevel(item("repo.merged")), "good");
  assert.equal(feedLevel(item("repo.denied")), "warn");
  assert.equal(feedLevel(item("sandbox.limit_hit", { limit: "time" })), "warn");
});

test("an org approved by the owner reads as yours; a small job's automatic approval does not", () => {
  const item = (actor) => ({ type: "org.approved", actor, p: {}, ts: "" });
  assert.equal(feedText(item("owner"), (id) => id), "You approved the org");
  const auto = feedText(item("system"), (id) => id);
  assert.doesNotMatch(auto, /^You /);
  assert.match(auto, /automatically/);
  assert.equal(feedLevel(item("system")), "info");
  assert.equal(feedLevel(item("owner")), "owner");
});
