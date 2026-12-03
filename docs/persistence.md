# AI Corp: Persistence

One database holds everything: live state, history, checkpoints and the job queue.
SQLite by default; Postgres when `AICORP_DATABASE_URL=postgresql://...` is set.
There is no Redis and no second store.

## Choosing the backend
- Unset `AICORP_DATABASE_URL`: SQLite files under the aicorp home folder.
  `aicorp.sqlite` holds the store; `checkpoints.sqlite` holds LangGraph checkpoints.
  Used for local runs, development and every test. No Docker needed.
- `AICORP_DATABASE_URL=postgresql://...`: events, agents, memos, ledger, queue and
  checkpoints all move to that Postgres database together. Never one without the others.
- Every component opens the store through `bus/factory.py open_store` and the checkpointer
  through `runtime/checkpoint.py open_checkpointer`. Nothing opens SQLite directly.

## The event log is the source of truth
Every action in a run is appended to the `events` table, in `seq` order per run.
- Append-only: triggers reject UPDATE and DELETE (and TRUNCATE on Postgres).
- Hash-chained per run (`bus/hashchain.py`): each event stores `prev_hash` and `hash`,
  computed in the same transaction that inserts it. `aicorp audit <run_id>` recomputes the
  chain and reports the first event that was changed, removed or reordered.
- Live views (org chart, task board, token counts, the office floor) are read from the
  tables below or rebuilt from events (`bus/replay.py`, which can also show a run as it
  was at any earlier `seq`).

## Tables (bus/schema.sql, migrations/0001_initial.sql for Postgres)
| Table | Holds |
|---|---|
| `events` | The append-only, hash-chained log of everything that happened |
| `runs` | One row per project run and its status |
| `agents` | Every agent hired in a run, its role, model, budget and status. Retired agents stay |
| `memos` | Agent inboxes and messages, including owner memos to the CEO |
| `ledger` | Token use and cost per LLM call, per agent and per run |
| `artifacts` | Files and outputs a run produced |
| `templates` | Company setups saved from past runs |
| `eval_results` | Eval suite results |
| `jobs` | The run queue (created by `runtime/queue.py`) |

## Checkpoints and crash recovery
- LangGraph saves a checkpoint after every superstep (SqliteSaver, or PostgresSaver on
  the same Postgres database).
- `aicorp resume <run_id>` continues an unfinished run in a new process. Only the agent
  turns that were cut off run again. Repeated tool calls are no-ops (same file content,
  same memo key), so their effects are not duplicated. LLM calls in a repeated turn are
  made and charged again, and each charge still matches one `llm.call` event.
- Budget reservations live in memory, so a crash never leaks reserved budget.

## Queue and workers
- `aicorp submit` puts a job (start a run, approve its org, answer a meeting seat) on the
  `jobs` table. Any number of `aicorp worker` processes claim jobs.
- Claims are atomic: SQLite uses `BEGIN IMMEDIATE`; Postgres uses an advisory lock.
- One job per run at a time, in submit order. Different runs run in parallel.
- Each claim holds a lease. If a worker dies, another worker re-claims the job after the
  lease runs out, and the run continues from its checkpoint.
- Job state changes and their `job.*` events are written in one transaction, so the
  hash chain stays intact.

## Live updates to the UI
The office page opens an EventSource on `/api/runs/{id}/stream`. The server polls the
event log every 0.25 s and sends new events. A reconnecting browser sends `Last-Event-ID`
and picks up where it stopped. See docs/event-stream.md.

## How a run flows
1. The owner starts a project: a job is queued and a `runs` row is created.
2. Agents work; every action is appended to `events` and the matching tables, in one
   transaction.
3. A checkpoint is saved after every superstep.
4. The UI streams new events from the log as they land.
5. On a crash or restart, `aicorp resume` (or a worker re-claiming the job) continues from
   the latest checkpoint.
6. A finished run needs no copy step: its full history is already in the database.

## Not done / possible later
- CI has no Postgres service yet, so the Postgres parity tests skip there.
- No retention or cleanup policy: finished runs, events and checkpoints are kept forever.
- Redis (or Postgres LISTEN/NOTIFY) could replace the 0.25 s polling if many workers and
  viewers make it too slow. It would only carry notifications; the database stays the
  only store.
