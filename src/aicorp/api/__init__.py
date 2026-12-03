"""V4 API (FastAPI). FROZEN route table (Phase 0); stream S1 implements app.py, runner.py
and server.py, stream S3 implements voice.py.

All routes are under /api; the UI is served at / (src/aicorp/ui, static files).

| method | path | body / query | response | notes |
|---|---|---|---|---|
| GET  | /api/health | - | {"ok": true, "fake": bool, "demo": str or null} | |
| GET  | /api/runs | - | list[RunSummary] | newest first |
| POST | /api/runs | StartRunRequest | 202 ActionAccepted | planning runs in the background |
| GET  | /api/runs/{run_id} | - | RunSummary | 404 unknown run |
| GET  | /api/runs/{run_id}/events | after_seq=0, limit=5000 | list[event JSON] | backlog, for replay |
| GET  | /api/runs/{run_id}/stream | after_seq=0 (or Last-Event-ID) | text/event-stream | docs/event-stream.md |
| GET  | /api/runs/{run_id}/org | - | list[AgentSpec JSON] | scripts/CLI only, not the UI |
| GET  | /api/runs/{run_id}/memos | - | list[Memo JSON] | scripts/CLI only, not the UI |
| GET  | /api/runs/{run_id}/snapshot | at_seq (optional) | CompanySnapshot | bus.replay.snapshot |
| POST | /api/runs/{run_id}/approve | ApproveRequest | 202 ActionAccepted | 409 if not awaiting approval |
| POST | /api/runs/{run_id}/say | SayRequest | 202 ActionAccepted | 409 if no meeting seat waits |
| POST | /api/runs/{run_id}/budget | BudgetRequest | 202 ActionAccepted | 409 if no budget pause waits |
| POST | /api/runs/{run_id}/kill | KillRequest | 200 ActionAccepted | works while an action runs |
| GET  | /api/voice/config | - | VoiceConfig | stream S3 (api/voice.py router) |

Errors: 404 {"detail": ...} unknown run, 409 wrong state or an action already running for
that run, 422 validation. The kill route never waits for the run's action lock.
"""
