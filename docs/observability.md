# Observability: traces, spans, handoffs, cost and failures

Goal: for any run, answer **who did what, who managed whom, who handed off to whom, what
it cost, and where it failed**.

This builds the owner's observability spec (2026-12-04) on the run's **event log**, which is
already the one source of truth (docs/event-stream.md). It adds no Redis, no new tables
and no second store. Every view below is folded from the events, so it is the same for a
live run, a finished run and a replay.

## Model

| Spec concept | Here |
|---|---|
| Trace (`trace_id`) | One run. `trace_id` = `run_id`. (The OpenTelemetry trace of a run also derives its id from `run_id`; see observability/tracing.py.) |
| Span (`span_id`, `parent_span_id`) | A `span.started` / `span.ended` pair. The span id is the `span.started` event's `id`. A nested span's `span.started` has `parent_event_id` = its parent span's id. |
| Event inside a span | Any event written while the span is open (same run, same thread or context) gets `parent_event_id` = span id, stamped in `EventLog.append`. |
| Edge `manages` | `agent.hired` (payload `parent_id`) and `agent.reparented`. |
| Edge `delegate` / `handoff` | `memo.sent`. **delegate**: manager (or owner) to a direct report. **report**: a report up to its manager. **handoff**: between peers. **system**: from `system` (e.g. a failed turn). |
| `agent.spawn` / `agent.terminate` | `agent.hired` / `agent.retired` (who, by whom, reason, when). |
| `llm.call`, `tool.call`, `git.pr`, `test.run`, `guardrail`, `hr.action`, `human.input` | The existing `llm.call`, `tool.call`, `repo.*`, `test.started`/`test.verdict`, `budget.*`/`tool.denied`/`freeze.*`/`alert.raised`, `hr.report`/`agent.*`, `human.*` events. |
| `error` | `span.ended` with status `error` (plus `error_type`, a redacted `error`). The failure view also collects failed `llm.call`/`tool.call` events, denials, budget hits, failed verdicts, `run.failed` and alerts. |

### Which work is a span

| Span name | Opened by | Actor |
|---|---|---|
| `agent_turn` | runtime/agent_turn.py, one per agent turn | the agent |
| `ceo_plan`, `apply_org`, `meeting` | runtime/graph.py node wrapper | the CEO |
| `tester_prepare`, `tester_run` | runtime/graph.py node wrapper | the tester |
| `hr_payroll` | roles/hr.py, only when a payroll report is written | HR |
| `finish` | runtime/graph.py node wrapper | system |

`dispatcher`, `human_gate` and `hr_check` are bookkeeping and stay untraced. A node that
pauses for the owner (`interrupt()`) ends its span with status `interrupted`, and a new span
opens when it resumes.

Span statuses: `ok`, `error`, `aborted` (out of budget, rate limit), `halted` (kill switch,
company cap), `interrupted` (waiting on the owner); derived: `open`, and `unfinished` for a
span still open when the run ended.

Spans never raise into callers. If `span.started` cannot be written, the work runs untraced.
`span.started` and `span.ended` are quiet in the office feed and do not change the
`CompanySnapshot` (docs/event-stream.md: every other event type only bumps
`last_seq` / `event_count`).

## Views

Code: `aicorp.observability.trace` (`build_trace`, `agent_activity`, `filter_events`).

1. **Who managed whom**: the org tree, nodes with status, tokens, cost and error count.
2. **Who handed off to whom**: memo edges with kind, reason (the memo subject) and the span
   they were sent from.
3. **Timeline**: spans per agent on a time axis, coloured by status.
4. **Agent activity**: one agent's spans, LLM calls, tool calls, memos in and out, hires,
   artifacts, tests and repo events, in order.
5. **Cost and tokens**: per agent, team and model (from `llm.call`).
6. **Failures**: everything that went wrong, oldest first, with each one's span chain;
   the **first failure** (the first error-severity item); **handoff loops** (two agents
   passing memos back and forth more than 3 round trips in a row); spans left unfinished.
7. **Replay**: the existing `aicorp replay` and the office's Replay mode.

## Where to see it

- **Office UI**: the **Trace** panel in the side menu of an open project. It refreshes
  every few seconds while it is open on a live run. Click an agent for its activity.
- **CLI**: `aicorp trace <run_id>` prints the tree, handoffs, spans, cost by model and
  failures; `--agent <name or id>` prints one agent's activity; `--json` for either.
- **HTTP** (all read-only):

```
GET /api/traces                                list (status, duration, tokens, cost, errors)
GET /api/traces/{id}                           everything below in one object
GET /api/traces/{id}/summary
GET /api/traces/{id}/tree                      org tree + manages edges
GET /api/traces/{id}/handoffs?kind=            memo edges (+ loops)
GET /api/traces/{id}/spans                     timeline
GET /api/traces/{id}/events?agent=&type=&span= filtered events (type may be a prefix: "repo.")
GET /api/traces/{id}/cost                      by agent / team / model
GET /api/traces/{id}/failures                  failures + first failure
GET /api/traces/{id}/agents/{agent}/activity   agent by id or name
GET /api/agents/{agent_id}/activity
GET /api/traces/{id}/live                      307 to the run's SSE stream
```

- **Logs**: each JSON line in `<AICORP_HOME>/aicorp.log` written inside a span carries
  `trace_id`, `span_id`, `span` and `agent_id`, taken from the open span (a `contextvar`),
  so no caller passes ids by hand.
- **OpenTelemetry**: unchanged; `AICORP_OTEL_EXPORTER=otlp` exports the per-run trace to
  Langfuse, Jaeger or Tempo (observability/tracing.py).

Example questions:
- "Who passed what to the planner?" `GET /api/traces/{id}/handoffs`, filter `to_name`.
- "Why is this run expensive?" `GET /api/traces/{id}/cost` (`by_agent`, `by_model`).
- "Which agent failed first?" `aicorp trace <id>`, last block.
- "Who opened PR #12?" `GET /api/traces/{id}/events?type=repo.pr_opened`, the `actor_id`.

## What the spec asked for that is not built (and why)

- **Redis Streams and a WebSocket**: the SSE stream on the event log already gives the
  live feed (`/api/runs/{id}/stream`, resumable by `seq`).
- **Separate `traces/agents/spans/edges/llm_usage` tables**: they would copy the event
  log, and two stores can disagree. Both the SQLite and the Postgres stores already keep
  the events (with `parent_event_id`). If folding gets slow on very long runs, the next
  step is a cache keyed by `(run_id, last_seq)`, not new tables.
- **Blob store for big payloads**: event payloads keep short, redacted previews already;
  files live in the run's workspace.
- **Alerts that block**: handoff loops and unfinished spans are *reported* in the failure
  view; they do not stop the run. Spend alerts (`alert.raised`) and the existing budget,
  hiring-depth and freeze guards are unchanged.
- **Retention jobs and per-user isolation**: AI Corp is single-owner and local; nothing
  changes there.
