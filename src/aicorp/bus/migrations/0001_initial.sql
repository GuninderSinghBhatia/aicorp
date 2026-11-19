-- Postgres schema v1 (V5 S1). Mirrors bus/schema.sql (SQLite) table for table.
-- Timestamps are TIMESTAMPTZ (UTC). JSON columns are TEXT holding the exact JSON the
-- store wrote, so a stored-then-read event hashes to the same bytes (bus/hashchain.py).
-- `ord` columns give the creation order SQLite gets from rowid.

-- Append only. No UPDATE, DELETE or TRUNCATE ever (enforced by the triggers below).
CREATE TABLE events (
    seq             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id              TEXT NOT NULL UNIQUE,
    ts              TIMESTAMPTZ NOT NULL,
    company_id      TEXT NOT NULL,
    run_id          TEXT NOT NULL,
    type            TEXT NOT NULL,
    actor_id        TEXT NOT NULL,
    target_id       TEXT,
    payload_json    TEXT NOT NULL DEFAULT '{}',
    tokens_in       BIGINT NOT NULL DEFAULT 0,
    tokens_out      BIGINT NOT NULL DEFAULT 0,
    cost_usd        DOUBLE PRECISION NOT NULL DEFAULT 0,
    parent_event_id TEXT,
    prev_hash       TEXT,
    hash            TEXT
);
CREATE INDEX idx_events_run ON events (run_id, seq);
CREATE INDEX idx_events_type ON events (run_id, type);

CREATE FUNCTION aicorp_events_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'events are append-only' USING ERRCODE = 'raise_exception';
END;
$$;

CREATE TRIGGER events_no_update BEFORE UPDATE ON events
    FOR EACH ROW EXECUTE FUNCTION aicorp_events_append_only();
CREATE TRIGGER events_no_delete BEFORE DELETE ON events
    FOR EACH ROW EXECUTE FUNCTION aicorp_events_append_only();
CREATE TRIGGER events_no_truncate BEFORE TRUNCATE ON events
    FOR EACH STATEMENT EXECUTE FUNCTION aicorp_events_append_only();

CREATE TABLE runs (
    ord                    BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    id                     TEXT PRIMARY KEY,
    goal                   TEXT NOT NULL,
    template               TEXT NOT NULL,
    company_budget_usd     DOUBLE PRECISION NOT NULL,
    status                 TEXT NOT NULL,
    killed                 BOOLEAN NOT NULL DEFAULT FALSE,
    approved_proposal_json TEXT,
    done_declared          BOOLEAN NOT NULL DEFAULT FALSE,
    tester_attempts        INTEGER NOT NULL DEFAULT 0,
    superstep              INTEGER NOT NULL DEFAULT 0,
    hiring_frozen          BOOLEAN NOT NULL DEFAULT FALSE,
    failure_reason         TEXT,
    created_at             TIMESTAMPTZ NOT NULL,
    finished_at            TIMESTAMPTZ
);

CREATE TABLE agents (
    ord                   BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    id                    TEXT PRIMARY KEY,
    run_id                TEXT NOT NULL REFERENCES runs (id),
    name                  TEXT NOT NULL,
    role                  TEXT NOT NULL,
    team                  TEXT NOT NULL,
    parent_id             TEXT,
    reports_to            TEXT NOT NULL,
    system_prompt         TEXT NOT NULL,
    tools_json            TEXT NOT NULL,
    model                 TEXT NOT NULL,
    budget_usd            DOUBLE PRECISION NOT NULL,
    can_hire              BOOLEAN NOT NULL DEFAULT FALSE,
    max_children          INTEGER NOT NULL DEFAULT 0,
    depth                 INTEGER NOT NULL,
    protected             BOOLEAN NOT NULL DEFAULT FALSE,
    status                TEXT NOT NULL,
    created_at            TIMESTAMPTZ NOT NULL,
    last_active_at        TIMESTAMPTZ NOT NULL,
    last_active_superstep INTEGER NOT NULL DEFAULT 0,
    UNIQUE (run_id, name)
);
CREATE INDEX idx_agents_run ON agents (run_id, ord);
CREATE INDEX idx_agents_parent ON agents (parent_id);

CREATE TABLE memos (
    ord                BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    id                 TEXT PRIMARY KEY,
    run_id             TEXT NOT NULL REFERENCES runs (id),
    kind               TEXT NOT NULL,
    from_id            TEXT NOT NULL,
    to_id              TEXT NOT NULL,
    subject            TEXT NOT NULL,
    body               TEXT NOT NULL,
    artifact_refs_json TEXT NOT NULL DEFAULT '[]',
    requires_response  BOOLEAN NOT NULL DEFAULT FALSE,
    thread_id          TEXT NOT NULL,
    created_at         TIMESTAMPTZ NOT NULL,
    read_at            TIMESTAMPTZ
);
CREATE INDEX idx_memos_inbox ON memos (to_id, read_at);
CREATE INDEX idx_memos_run ON memos (run_id, ord);

CREATE TABLE ledger (
    ord        BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    id         TEXT PRIMARY KEY,
    run_id     TEXT NOT NULL REFERENCES runs (id),
    agent_id   TEXT NOT NULL,
    model      TEXT NOT NULL,
    tokens_in  BIGINT NOT NULL,
    tokens_out BIGINT NOT NULL,
    usd        DOUBLE PRECISION NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX idx_ledger_run ON ledger (run_id, agent_id);
CREATE INDEX idx_ledger_agent ON ledger (agent_id);

CREATE TABLE artifacts (
    ord        BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    id         TEXT PRIMARY KEY,
    run_id     TEXT NOT NULL REFERENCES runs (id),
    path       TEXT NOT NULL,
    sha256     TEXT NOT NULL,
    author_id  TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX idx_artifacts_run ON artifacts (run_id, ord);

CREATE TABLE templates (
    name          TEXT PRIMARY KEY,
    yaml          TEXT NOT NULL,
    source_run_id TEXT,
    created_at    TIMESTAMPTZ NOT NULL
);

CREATE TABLE eval_results (
    ord            BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    id             TEXT PRIMARY KEY,
    eval_run_id    TEXT NOT NULL,
    task           TEXT NOT NULL,
    run_id         TEXT,
    git_commit     TEXT,
    passed         BOOLEAN NOT NULL,
    hidden_exit    INTEGER,
    status         TEXT NOT NULL,
    usd            DOUBLE PRECISION NOT NULL DEFAULT 0,
    tokens_in      BIGINT NOT NULL DEFAULT 0,
    tokens_out     BIGINT NOT NULL DEFAULT 0,
    wall_s         DOUBLE PRECISION NOT NULL DEFAULT 0,
    agents_hired   INTEGER NOT NULL DEFAULT 0,
    memos_sent     INTEGER NOT NULL DEFAULT 0,
    tester_retries INTEGER NOT NULL DEFAULT 0,
    created_at     TIMESTAMPTZ NOT NULL
);
CREATE INDEX idx_eval_results_run ON eval_results (eval_run_id, ord);
