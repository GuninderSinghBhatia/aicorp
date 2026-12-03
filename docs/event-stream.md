# Event stream and company snapshot (V4 contract, FROZEN in Phase 0)

The office UI, `aicorp replay` and the API all read ONE thing: the run's event log.
This file fixes (1) the wire format of an event and (2) the rules that fold a list of
events into a `CompanySnapshot`. Two implementations of the rules exist and must agree
exactly (an integration test compares them on the same fixtures):

- Python: `aicorp.bus.replay.snapshot(events)` (stream S4)
- JavaScript: `reduce(state, event)` in `src/aicorp/ui/state.js` (stream S2)

No other input is allowed for the UI's run state: no REST call for org, memos or spend
(those endpoints exist for scripts and the CLI). That is the V4 acceptance check "UI state
is derived only from the event stream".

## 1. Wire format

One event = `Event.model_dump(mode="json")`:

```json
{"seq": 42, "id": "01M7...", "ts": "2026-11-17T13:46:48.123456Z", "company_id": "...",
 "run_id": "01M7...", "type": "memo.sent", "actor_id": "01M7...", "target_id": "01M7...",
 "payload": {...}, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0,
 "parent_event_id": null}
```

`seq` is strictly increasing within a database. Secrets never reach payloads (redacted at
write). `actor_id` / `target_id` may be an agent id, `"owner"` or `"system"`.

SSE (`GET /api/runs/{run_id}/stream?after_seq=N`, also honours `Last-Event-ID`):

```
id: 42
event: memo.sent
data: <the event JSON on one line>

```

plus `event: ping` / `data: {}` every 15 s while idle, and a final
`event: end` / `data: {"status": "<terminal status>"}` after the run's terminal event
(run.finished / run.failed) has been sent. The client may reconnect with `after_seq`.

## 2. Payloads used by the snapshot

| type | actor | target | payload keys used |
|---|---|---|---|
| run.started | owner | - | goal, template, budget_usd |
| org.template_selected | ceo | - | template |
| org.proposed | ceo | - | the OrgProposal (roles, spec, acceptance_criteria, test_command, rubric) |
| human.interrupt | system | owner | kind ("org_approval", "meeting" or "budget_topup"), meeting_id, round, trigger, proposal_event_id; budget_topup: reason, message, spent_usd, cap_usd, agents, suggested_usd, max_add_usd |
| human.reply | owner | - | kind, approved, note, say, skipped, meeting_id, round; budget_topup: add_usd, stop |
| task.updated | changer | task owner | task_id, status, owner_id, note |
| budget.topped_up | owner | - | old_cap, new_cap, added, reason |
| org.approved | owner | - | the approved OrgProposal |
| org.rejected | owner | - | note |
| agent.hired | hirer/system | new agent id | name, role, team, parent_id, reports_to, tools, model, budget_usd, depth, protected |
| agent.idle / agent.reactivated / agent.retired | any | agent id | reason |
| budget.charged | agent | - | usd, model, tokens_in, tokens_out |
| budget.exceeded | system | agent id (scope agent) | scope ("agent" or "company"), agent_id |
| tool.denied | agent | - | tool, reason |
| llm.call / tool.call | agent | - | (activity only) |
| freeze.on / freeze.off | any | - | reason |
| memo.sent | sender | recipient | memo_id, kind, subject, body, artifact_refs, thread_id |
| memo.read | reader | memo id | - |
| meeting.started | ceo | - | trigger, agenda, participant_names, max_rounds (meeting id = this event's `id`) |
| meeting.message | speaker | - | meeting_id, round, speaker, text |
| meeting.decision | ceo | - | meeting_id, trigger, decision, owner_input |
| artifact.written | author | - | artifact_id, path |
| test.verdict | tester | - | the Verdict (passed, exit_code, failures, checks, kind, scores, attempt, ...) |
| killswitch.engaged | owner | - | reason |
| run.finished | system | - | reason |
| run.failed | system | - | status ("failed" or "halted"), reason |

Every other event type only bumps `last_seq` / `event_count`.

Edge cases (decided by the Lead after S4's change request; both implementations follow them):
- A missing payload key folds to the CompanySnapshot default: "" for strings, 0 for numbers,
  [] for lists, null for parent_id / thread_id / decision / owner_input.
- A value of the WRONG type counts as missing (V4 review): string fields take only JSON
  strings; parent_id / new_parent_id / thread_id / decision / reason only strings, else
  null; numbers only finite JSON numbers (never booleans); round / max_rounds only whole
  numbers; artifact_refs / participant_names keep only their string items; protected is
  true only for JSON true; owner_input is any JSON value. agent.hired with a missing or
  EMPTY target_id is ignored.
- org.rejected is not folded; human.reply only clears `pending`. A rejected run therefore
  stays "awaiting_approval" until its run.failed arrives.
- memo.read acts on the FIRST memo with that id. meeting.message / meeting.decision for an
  unknown meeting_id, agent.hired without target_id, and agent events for unknown agent ids
  are ignored. A re-hire of a known id replaces the agent in place (keeps its position).
- An event without seq counts as seq 0.

## 3. Folding rules (apply in seq order; every event first sets last_seq = seq, event_count += 1)

Run:
- run.started: run_id, goal, template, cap_usd = budget_usd; status = "planning".
- org.template_selected: template = payload.template.
- org.proposed: proposal = payload.
- human.interrupt: pending = {kind: payload.kind, seq, payload}; if kind == "org_approval": status = "awaiting_approval".
- human.reply: pending = null.
- org.approved: status = "running"; proposal = payload.
- killswitch.engaged: killed = true.
- freeze.on / freeze.off: hiring_frozen = true / false.
- run.finished: status = "finished"; failure_reason = null; pending = null.
- run.failed: status = payload.status if it is "halted" else "failed"; failure_reason = payload.reason; pending = null.
- test.verdict: verdict = payload.

Agents (`agents` keeps hire order):
- agent.hired: agents[target_id] = {id: target_id, name, role, team, parent_id, reports_to, protected, budget_usd, spent_usd: 0, status: "active", unread: 0, last_active_seq: 0, blocked_seq: 0}.
- agent.idle / agent.reactivated / agent.retired: agents[target_id].status = "idle" / "active" / "retired" (unknown ids are ignored).
- budget.charged: spent_usd += usd (run total); if actor_id is a known agent: its spent_usd += usd.
- budget.allocated: agents[target_id].budget_usd = payload.new (hire carve-out, retire refund).
- agent.reparented: agents[target_id].parent_id = payload.new_parent_id; reports_to = payload.reports_to.
- llm.call / tool.call with a known agent actor: last_active_seq = seq.
- tool.denied with a known agent actor, or budget.exceeded with scope "agent" and a known payload.agent_id: that agent's blocked_seq = seq.

Memos (`memos` keeps send order):
- memo.sent: append {id: payload.memo_id, seq, kind, from_id: actor_id, to_id: target_id, subject, body, artifact_refs (default []), thread_id, read: false}; if to_id is a known agent: its unread += 1.
- memo.read: the memo whose id == target_id: if not yet read, read = true, and if its to_id is a known agent: unread = max(0, unread - 1).

Meetings (`meetings` keeps start order):
- meeting.started: append {id: event.id, seq, trigger, agenda, participant_names, max_rounds, transcript: [], decision: null, owner_input: null, open: true}.
- meeting.message: append {seq, round, speaker, text} to the meeting with id payload.meeting_id.
- meeting.decision: that meeting's decision, owner_input; open = false.

Artifacts: artifact.written: artifacts[path] = artifact_id.

Task board (`tasks` keeps creation order; 2026-12-03):
- memo.sent with kind "task" whose target_id is a known agent that is not protected: append {id: payload.memo_id, seq, title: subject, owner_id: target_id, created_by: actor_id, status: "todo", note: "", updated_seq: seq}.
- memo.read that marks a memo read (see Memos): the task with id == that memo's id, if its status is "todo": status = "in_progress", updated_seq = seq.
- task.updated: the task with id == payload.task_id (any other value: ignored): status = payload.status if it is one of todo / in_progress / blocked / done; owner_id = payload.owner_id if it is a known agent's id; note = payload.note (string, else ""); updated_seq = seq.

Budget (2026-12-03): budget.topped_up: cap_usd = payload.new_cap.

Derived agent activity (computed when the snapshot is read, never stored):
1. status "retired" -> "retired"; 2. run status is finished/failed/halted -> "idle";
2b. pending is set (the company waits on the owner) or killed -> "idle";
3. status "idle" -> "idle"; 4. blocked_seq > last_active_seq -> "blocked";
5. last_active_seq > 0 and last_seq - last_active_seq <= ACTIVITY_WINDOW (20) -> "working";
6. otherwise "idle".

Money is summed in seq order with plain float addition (both languages give the same
IEEE-754 result); comparisons in tests use a 1e-9 tolerance.

## 4. Snapshot JSON shape

See `aicorp.bus.replay.CompanySnapshot` (field names are the JSON keys). The JS reducer's
state is the same object, with `activity` filled in by `view(state)`.
