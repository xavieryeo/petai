"""The initial schema.

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

SCHEMA = """
CREATE TABLE blobs (
    content_hash TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    mime_type TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (content_hash)
);

CREATE TABLE counters (
    prefix TEXT NOT NULL,
    value INTEGER NOT NULL,
    PRIMARY KEY (prefix)
);

CREATE TABLE edges (
    source_id TEXT NOT NULL,
    destination_id TEXT NOT NULL,
    relationship TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (source_id, destination_id, relationship)
);
CREATE INDEX idx_edges_dst ON edges (destination_id, relationship);

CREATE TABLE engagements (
    id TEXT NOT NULL,
    name TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    archived_at REAL,
    PRIMARY KEY (id)
);

CREATE TABLE events (
    seq INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    engagement_id TEXT,
    task_id TEXT,
    kind TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX idx_events_task ON events (task_id);

CREATE TABLE invocations (
    id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    engagement_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL,
    error_kind TEXT,
    context_artifact TEXT,
    response_artifact TEXT,
    session_id TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    latency_ms INTEGER,
    created_at REAL NOT NULL,
    PRIMARY KEY (id)
);

CREATE TABLE nodes (
    id TEXT NOT NULL,
    type TEXT NOT NULL,
    engagement_id TEXT NOT NULL,
    metadata TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (id)
);
CREATE INDEX idx_nodes_type ON nodes (engagement_id, type);

CREATE TABLE observations (
    id TEXT NOT NULL,
    engagement_id TEXT NOT NULL,
    target_id TEXT,
    task_id TEXT,
    kind TEXT NOT NULL,
    statement TEXT NOT NULL,
    data TEXT NOT NULL,
    status TEXT NOT NULL,
    confidence REAL,
    version INTEGER NOT NULL,
    supersedes_id TEXT,
    author TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (id)
);
CREATE INDEX idx_obs_target ON observations (engagement_id, target_id, status);

CREATE TABLE provider_state (
    provider TEXT NOT NULL,
    paused_until REAL,
    pause_reason TEXT,
    PRIMARY KEY (provider)
);

CREATE TABLE evidence (
    id TEXT NOT NULL,
    observation_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    selector TEXT NOT NULL,
    excerpt_sha256 TEXT NOT NULL,
    relationship TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(observation_id) REFERENCES observations (id)
);

CREATE TABLE targets (
    id TEXT NOT NULL,
    engagement_id TEXT NOT NULL,
    name TEXT NOT NULL,
    address TEXT NOT NULL,
    weight INTEGER DEFAULT 1 NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (engagement_id, address),
    FOREIGN KEY(engagement_id) REFERENCES engagements (id)
);

CREATE TABLE tasks (
    id TEXT NOT NULL,
    engagement_id TEXT NOT NULL,
    target_id TEXT,
    parent_id TEXT,
    root_id TEXT NOT NULL,
    depth INTEGER NOT NULL,
    ancestor_ids TEXT NOT NULL,
    type TEXT NOT NULL,
    objective TEXT NOT NULL,
    state TEXT NOT NULL,
    priority INTEGER NOT NULL,
    dependencies TEXT NOT NULL,
    budget TEXT NOT NULL,
    usage TEXT NOT NULL,
    params TEXT NOT NULL,
    context_refs TEXT NOT NULL,
    checkpoint TEXT NOT NULL,
    pending_job TEXT,
    idempotency_key TEXT,
    lease_owner TEXT,
    lease_expires_at REAL,
    cancel_requested INTEGER DEFAULT 0 NOT NULL,
    deadline_at REAL,
    result TEXT,
    error TEXT,
    ready_since REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (engagement_id, idempotency_key),
    FOREIGN KEY(engagement_id) REFERENCES engagements (id),
    FOREIGN KEY(target_id) REFERENCES targets (id),
    FOREIGN KEY(parent_id) REFERENCES tasks (id)
);
CREATE INDEX idx_tasks_parent ON tasks (parent_id);
CREATE INDEX idx_tasks_state ON tasks (state);
CREATE INDEX idx_tasks_target ON tasks (target_id, state);

CREATE TABLE executions (
    id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    engagement_id TEXT NOT NULL,
    target_id TEXT,
    argv TEXT NOT NULL,
    purpose TEXT NOT NULL,
    status TEXT NOT NULL,
    pid INTEGER,
    exit_code INTEGER,
    started_at REAL,
    finished_at REAL,
    stdout_artifact TEXT,
    stderr_artifact TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(task_id) REFERENCES tasks (id)
);
"""


def upgrade() -> None:
    for statement in SCHEMA.split(";"):
        if statement.strip():
            op.execute(statement)


def downgrade() -> None:
    message = "downgrading below the first revision is not supported"
    raise NotImplementedError(message)
