-- SQLite schema. FROZEN CONTRACT (Phase 0). Part C 2.3.
-- Timestamps are ISO-8601 UTC strings. JSON columns hold pydantic model dumps.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- Append only. No UPDATE or DELETE ever (enforced by triggers below).
CREATE TABLE IF NOT EXISTS events (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    id              TEXT NOT NULL UNIQUE,
    ts              TEXT NOT NULL,
    company_id      TEXT NOT NULL,
    run_id          TEXT NOT NULL,
    type            TEXT NOT NULL,
    actor_id        TEXT NOT NULL,
    target_id       TEXT,
    payload_json    TEXT NOT NULL DEFAULT '{}',
    tokens_in       INTEGER NOT NULL DEFAULT 0,
    tokens_out      INTEGER NOT NULL DEFAULT 0,
    cost_usd        REAL NOT NULL DEFAULT 0,
    parent_event_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(run_id, type);

CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;

CREATE TABLE IF NOT EXISTS runs (
    id                     TEXT PRIMARY KEY,
    goal                   TEXT NOT NULL,
    template               TEXT NOT NULL,
    company_budget_usd     REAL NOT NULL,
    status                 TEXT NOT NULL,
    killed                 INTEGER NOT NULL DEFAULT 0,
    approved_proposal_json TEXT,
    done_declared          INTEGER NOT NULL DEFAULT 0,
    tester_attempts        INTEGER NOT NULL DEFAULT 0,
    superstep              INTEGER NOT NULL DEFAULT 0,
    hiring_frozen          INTEGER NOT NULL DEFAULT 0,
    failure_reason         TEXT,
    created_at             TEXT NOT NULL,
    finished_at            TEXT
);

CREATE TABLE IF NOT EXISTS agents (
    id             TEXT PRIMARY KEY,
    run_id         TEXT NOT NULL REFERENCES runs(id),
    name           TEXT NOT NULL,
    role           TEXT NOT NULL,
    team           TEXT NOT NULL,
    parent_id      TEXT,
    reports_to     TEXT NOT NULL,
    system_prompt  TEXT NOT NULL,
    tools_json     TEXT NOT NULL,
    model          TEXT NOT NULL,
    budget_usd     REAL NOT NULL,
    can_hire       INTEGER NOT NULL DEFAULT 0,
    max_children   INTEGER NOT NULL DEFAULT 0,
    depth          INTEGER NOT NULL,
    protected      INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    last_active_at TEXT NOT NULL,
    last_active_superstep INTEGER NOT NULL DEFAULT 0,
    UNIQUE (run_id, name)
);

CREATE TABLE IF NOT EXISTS memos (
    id                 TEXT PRIMARY KEY,
    run_id             TEXT NOT NULL REFERENCES runs(id),
    kind               TEXT NOT NULL,
    from_id            TEXT NOT NULL,
    to_id              TEXT NOT NULL,
    subject            TEXT NOT NULL,
    body               TEXT NOT NULL,
    artifact_refs_json TEXT NOT NULL DEFAULT '[]',
    requires_response  INTEGER NOT NULL DEFAULT 0,
    thread_id          TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    read_at            TEXT
);
CREATE INDEX IF NOT EXISTS idx_memos_inbox ON memos(to_id, read_at);

CREATE TABLE IF NOT EXISTS ledger (
    id         TEXT PRIMARY KEY,
    run_id     TEXT NOT NULL REFERENCES runs(id),
    agent_id   TEXT NOT NULL,
    model      TEXT NOT NULL,
    tokens_in  INTEGER NOT NULL,
    tokens_out INTEGER NOT NULL,
    usd        REAL NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_run ON ledger(run_id, agent_id);

CREATE TABLE IF NOT EXISTS artifacts (
    id         TEXT PRIMARY KEY,
    run_id     TEXT NOT NULL REFERENCES runs(id),
    path       TEXT NOT NULL,
    sha256     TEXT NOT NULL,
    author_id  TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- V2+ (templates saved from runs). Present so the schema does not churn.
CREATE TABLE IF NOT EXISTS templates (
    name          TEXT PRIMARY KEY,
    yaml          TEXT NOT NULL,
    source_run_id TEXT,
    created_at    TEXT NOT NULL
);

-- V2: eval results (one row per task per eval run). Part C 2.17.
CREATE TABLE IF NOT EXISTS eval_results (
    id             TEXT PRIMARY KEY,
    eval_run_id    TEXT NOT NULL,
    task           TEXT NOT NULL,
    run_id         TEXT,
    git_commit     TEXT,
    passed         INTEGER NOT NULL,
    hidden_exit    INTEGER,
    status         TEXT NOT NULL,
    usd            REAL NOT NULL DEFAULT 0,
    tokens_in      INTEGER NOT NULL DEFAULT 0,
    tokens_out     INTEGER NOT NULL DEFAULT 0,
    wall_s         REAL NOT NULL DEFAULT 0,
    agents_hired   INTEGER NOT NULL DEFAULT 0,
    memos_sent     INTEGER NOT NULL DEFAULT 0,
    tester_retries INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL
);
