"""SQLite (WAL) authoritative state store.

A single asyncio event loop owns the only connection, so it is also the
database write coordinator. Every write that changes lifecycle state goes
through a transaction and appends to the `events` journal.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Literal, Self

SCHEMA_VERSION = 3

SCHEMA = """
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


class SchemaError(ValueError):
    """The workspace needs an explicit migration, or a newer application."""


class Database:
    def __init__(self, path: str | Path, *, mode: Literal["ro", "rw", "rwc"] = "rwc"):
        self.path = Path(path)
        self.conn = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode={mode}", uri=True, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        try:
            # Existing opens do not change journal mode or initialize schema.
            if mode == "rwc":
                self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA busy_timeout=5000")
        except BaseException:
            self.conn.close()
            raise
        self._depth = 0

    @classmethod
    def open_existing(cls, path: str | Path, *, read_only: bool = False) -> Self:
        db = cls(path, mode="ro" if read_only else "rw")
        try:
            db.validate_schema()
        except BaseException:
            db.close()
            raise
        return db

    def schema_version(self) -> int | None:
        if not self.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"):
            return None
        row = self.one("SELECT value FROM meta WHERE key='schema_version'")
        return int(row["value"]) if row else None

    def validate_schema(self) -> None:
        version = self.schema_version()
        if version != SCHEMA_VERSION:
            message = f"workspace schema {version}; expected {SCHEMA_VERSION}. Run `petai init` to migrate."
            raise SchemaError(message)

    def init_schema(self) -> None:
        version = self.schema_version()
        if version is not None and version not in (1, 2, SCHEMA_VERSION):
            message = f"unsupported workspace schema {version}; this application supports {SCHEMA_VERSION}"
            raise SchemaError(message)
        self.conn.executescript(SCHEMA)
        self.conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        version = int(self.one("SELECT value FROM meta WHERE key='schema_version'")["value"])
        if version == 1:
            with self:
                self.execute("ALTER TABLE tasks DROP COLUMN model_profile")
                self.execute("ALTER TABLE invocations DROP COLUMN tier")
                self.execute(
                    "UPDATE tasks SET pending_job=json_remove(pending_job, '$.tier'),"
                    " checkpoint=json_remove(checkpoint, '$.affinity_provider')"
                )
                self.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
            version = 2
        if version == 2:
            with self:
                self.execute("ALTER TABLE provider_state DROP COLUMN consecutive_failures")
                self.execute(
                    "UPDATE provider_state SET paused_until=NULL, pause_reason=NULL"
                    " WHERE pause_reason LIKE 'circuit open after % consecutive failures'"
                )
                self.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(SCHEMA_VERSION),))

    # -- transactions (re-entrant) -------------------------------------
    def __enter__(self) -> Self:
        if self._depth == 0:
            self.conn.execute("BEGIN IMMEDIATE")
        self._depth += 1
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._depth -= 1
        if self._depth == 0:
            self.conn.execute("ROLLBACK" if exc_type else "COMMIT")

    # -- helpers --------------------------------------------------------
    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def one(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def next_id(self, prefix: str) -> str:
        with self:
            row = self.one("SELECT value FROM counters WHERE prefix=?", (prefix,))
            value = (row["value"] if row else 0) + 1
            self.execute(
                "INSERT INTO counters(prefix, value) VALUES (?, ?) "
                "ON CONFLICT(prefix) DO UPDATE SET value=excluded.value",
                (prefix, value),
            )
        return f"{prefix}-{value:04d}"

    def event(
        self,
        kind: str,
        data: dict[str, Any] | None = None,
        *,
        task_id: str | None = None,
        engagement_id: str | None = None,
    ) -> None:
        self.execute(
            "INSERT INTO events(ts, engagement_id, task_id, kind, data) VALUES (?,?,?,?,?)",
            (time.time(), engagement_id, task_id, kind, json.dumps(data or {}, default=str)),
        )

    def close(self) -> None:
        self.conn.close()


def dumps(obj: Any) -> str:
    return json.dumps(obj, default=str, sort_keys=True)


def loads(text: str | None, default: Any = None) -> Any:
    if text is None:
        return default
    return json.loads(text)
