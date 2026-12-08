"""Schema v3: the schema of the last release before Alembic, verbatim.

New workspaces start here. Workspaces created by earlier releases already have these
tables; the upgrade stamps them at this revision (after upgrading v1 and v2 to v3)
instead of running it.

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

SCHEMA_V3 = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS counters (prefix TEXT PRIMARY KEY, value INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS engagements (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS targets (
    id TEXT PRIMARY KEY,
    engagement_id TEXT NOT NULL REFERENCES engagements(id),
    name TEXT NOT NULL,
    address TEXT NOT NULL,
    weight INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    UNIQUE (engagement_id, address)
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    engagement_id TEXT NOT NULL REFERENCES engagements(id),
    target_id TEXT REFERENCES targets(id),
    parent_id TEXT REFERENCES tasks(id),
    root_id TEXT NOT NULL,
    depth INTEGER NOT NULL,
    ancestor_ids TEXT NOT NULL,          -- materialised path (JSON list)
    type TEXT NOT NULL,
    objective TEXT NOT NULL,
    state TEXT NOT NULL,
    priority INTEGER NOT NULL,
    dependencies TEXT NOT NULL,          -- JSON list of task ids
    budget TEXT NOT NULL,                -- JSON
    usage TEXT NOT NULL,                 -- JSON: invocations, retries, executions
    params TEXT NOT NULL,                -- JSON handler parameters
    context_refs TEXT NOT NULL,          -- JSON list of node ids
    checkpoint TEXT NOT NULL,            -- JSON resumable handler state
    pending_job TEXT,                    -- JSON: next job to dispatch
    idempotency_key TEXT,
    lease_owner TEXT,
    lease_expires_at REAL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    deadline_at REAL,
    result TEXT,                         -- JSON
    error TEXT,
    ready_since REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (engagement_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state);
CREATE INDEX IF NOT EXISTS idx_tasks_target ON tasks(target_id, state);
CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_id);

CREATE TABLE IF NOT EXISTS executions (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    engagement_id TEXT NOT NULL,
    target_id TEXT,
    argv TEXT NOT NULL,
    purpose TEXT NOT NULL,
    status TEXT NOT NULL,                -- requested|running|completed|failed|killed|denied|orphaned
    pid INTEGER,
    exit_code INTEGER,
    started_at REAL,
    finished_at REAL,
    stdout_artifact TEXT,
    stderr_artifact TEXT,
    error TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    engagement_id TEXT NOT NULL,
    action TEXT NOT NULL,                -- JSON of the gated action
    reason TEXT NOT NULL,
    status TEXT NOT NULL,                -- pending|approved|denied
    decided_by TEXT,
    decided_at REAL,
    created_at REAL NOT NULL
);

-- Unified typed graph: artifacts, invocations, observations ... are nodes.
CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    engagement_id TEXT NOT NULL,
    metadata TEXT NOT NULL,              -- JSON
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_nodes_type ON nodes(engagement_id, type);

CREATE TABLE IF NOT EXISTS edges (
    source_id TEXT NOT NULL,
    destination_id TEXT NOT NULL,
    relationship TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (source_id, destination_id, relationship)
);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(destination_id, relationship);

CREATE TABLE IF NOT EXISTS blobs (
    content_hash TEXT PRIMARY KEY,
    storage_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    mime_type TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS observations (
    id TEXT PRIMARY KEY,
    engagement_id TEXT NOT NULL,
    target_id TEXT,
    task_id TEXT,
    kind TEXT NOT NULL,                  -- fact|service|finding|note ...
    statement TEXT NOT NULL,
    data TEXT NOT NULL,                  -- JSON structured payload
    status TEXT NOT NULL,                -- candidate|observed|validated|rejected|superseded
    confidence REAL,
    version INTEGER NOT NULL,
    supersedes_id TEXT,
    author TEXT NOT NULL,                -- runtime|parser|model:<invocation id>|human
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_obs_target ON observations(engagement_id, target_id, status);

CREATE TABLE IF NOT EXISTS evidence (
    id TEXT PRIMARY KEY,
    observation_id TEXT NOT NULL REFERENCES observations(id),
    artifact_id TEXT NOT NULL,
    selector TEXT NOT NULL,              -- JSON: {"lines":[a,b]} | {"bytes":[a,b]}
    excerpt_sha256 TEXT NOT NULL,
    relationship TEXT NOT NULL,          -- supports|contradicts
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS invocations (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    engagement_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL,                -- ok|error
    error_kind TEXT,
    context_artifact TEXT,
    response_artifact TEXT,
    session_id TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    latency_ms INTEGER,
    created_at REAL NOT NULL
);

-- Append-only journal: every state transition and scheduler decision.
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    engagement_id TEXT,
    task_id TEXT,
    kind TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id);

CREATE TABLE IF NOT EXISTS provider_state (
    provider TEXT PRIMARY KEY,
    paused_until REAL,
    pause_reason TEXT
);
"""


def upgrade() -> None:
    for statement in SCHEMA_V3.split(";"):
        if statement.strip():
            op.execute(statement)
    op.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '3')")


def downgrade() -> None:
    message = "downgrading below the first revision is not supported"
    raise NotImplementedError(message)
