"""SQLAlchemy models for the workspace database.

The tables are created and changed only by Alembic migrations (``petai/migrations``);
these models describe the schema at the head revision, and a test checks the two agree.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

from sqlalchemy import (
    REAL,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


class JSONText(TypeDecorator):
    """JSON stored as TEXT, decoded on load. Assign new values; in-place mutation is not tracked."""

    impl = Text
    cache_ok = True

    def __init__(self, *, sort_keys: bool = True) -> None:
        super().__init__()
        self.sort_keys = sort_keys

    def process_bind_param(self, value: Any, dialect) -> str | None:  # noqa: ARG002
        if value is None:
            return None
        return json.dumps(value, default=str, sort_keys=self.sort_keys)

    def process_result_value(self, value: str | None, dialect) -> Any:  # noqa: ARG002
        return None if value is None else json.loads(value)


class Base(DeclarativeBase):
    metadata = MetaData()

    def to_dict(self) -> dict[str, Any]:
        """Column values keyed by column name, JSON decoded: the shape services return.

        JSON values are copies. Callers often change a returned dict and pass it back
        (``usage["retries"] += 1``); sharing the ORM object's own dict would make that
        change invisible to SQLAlchemy, which would then skip the UPDATE.
        """
        return {prop.columns[0].name: deepcopy(getattr(self, prop.key)) for prop in self.__mapper__.column_attrs}

    @classmethod
    def column_attribute(cls, column: str) -> str:
        """The attribute mapped to a column name; ValueError for anything else."""
        for prop in cls.__mapper__.column_attrs:
            if prop.columns[0].name == column:
                return prop.key
        message = f"{cls.__tablename__} has no column {column!r}"
        raise ValueError(message)


class Meta(Base):
    __tablename__ = "meta"
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class Counter(Base):
    __tablename__ = "counters"
    prefix: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[int] = mapped_column(Integer)


class Engagement(Base):
    __tablename__ = "engagements"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    scope_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[float] = mapped_column(REAL)


class Target(Base):
    __tablename__ = "targets"
    __table_args__ = (UniqueConstraint("engagement_id", "address"),)
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    engagement_id: Mapped[str] = mapped_column(Text, ForeignKey("engagements.id"))
    name: Mapped[str] = mapped_column(Text)
    address: Mapped[str] = mapped_column(Text)
    weight: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[float] = mapped_column(REAL)


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        UniqueConstraint("engagement_id", "idempotency_key"),
        Index("idx_tasks_state", "state"),
        Index("idx_tasks_target", "target_id", "state"),
        Index("idx_tasks_parent", "parent_id"),
    )
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    engagement_id: Mapped[str] = mapped_column(Text, ForeignKey("engagements.id"))
    target_id: Mapped[str | None] = mapped_column(Text, ForeignKey("targets.id"))
    parent_id: Mapped[str | None] = mapped_column(Text, ForeignKey("tasks.id"))
    root_id: Mapped[str] = mapped_column(Text)
    depth: Mapped[int] = mapped_column(Integer)
    ancestor_ids: Mapped[list[str]] = mapped_column(JSONText())
    type: Mapped[str] = mapped_column(Text)
    objective: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    priority: Mapped[int] = mapped_column(Integer)
    dependencies: Mapped[list[str]] = mapped_column(JSONText())
    budget: Mapped[dict[str, Any]] = mapped_column(JSONText())
    usage: Mapped[dict[str, Any]] = mapped_column(JSONText())
    params: Mapped[dict[str, Any]] = mapped_column(JSONText())
    context_refs: Mapped[list[str]] = mapped_column(JSONText())
    checkpoint: Mapped[dict[str, Any]] = mapped_column(JSONText())
    pending_job: Mapped[dict[str, Any] | None] = mapped_column(JSONText())
    idempotency_key: Mapped[str | None] = mapped_column(Text)
    lease_owner: Mapped[str | None] = mapped_column(Text)
    lease_expires_at: Mapped[float | None] = mapped_column(REAL)
    cancel_requested: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    deadline_at: Mapped[float | None] = mapped_column(REAL)
    result: Mapped[Any] = mapped_column(JSONText(), nullable=True)
    error: Mapped[str | None] = mapped_column(Text)
    ready_since: Mapped[float | None] = mapped_column(REAL)
    created_at: Mapped[float] = mapped_column(REAL)
    updated_at: Mapped[float] = mapped_column(REAL)


class Execution(Base):
    __tablename__ = "executions"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    task_id: Mapped[str] = mapped_column(Text, ForeignKey("tasks.id"))
    engagement_id: Mapped[str] = mapped_column(Text)
    target_id: Mapped[str | None] = mapped_column(Text)
    argv: Mapped[list[str]] = mapped_column(JSONText())
    purpose: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)  # requested|running|completed|failed|killed|denied|orphaned
    pid: Mapped[int | None] = mapped_column(Integer)
    exit_code: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[float | None] = mapped_column(REAL)
    finished_at: Mapped[float | None] = mapped_column(REAL)
    stdout_artifact: Mapped[str | None] = mapped_column(Text)
    stderr_artifact: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[float] = mapped_column(REAL)


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    task_id: Mapped[str] = mapped_column(Text, ForeignKey("tasks.id"))
    engagement_id: Mapped[str] = mapped_column(Text)
    action: Mapped[dict[str, Any]] = mapped_column(JSONText())  # the gated ExecJob
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)  # pending|approved|denied
    decided_by: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[float | None] = mapped_column(REAL)
    created_at: Mapped[float] = mapped_column(REAL)


class Node(Base):
    """Unified typed graph: artifacts, invocations, observations ... are nodes."""

    __tablename__ = "nodes"
    __table_args__ = (Index("idx_nodes_type", "engagement_id", "type"),)
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    type: Mapped[str] = mapped_column(Text)
    engagement_id: Mapped[str] = mapped_column(Text)
    # "metadata" is reserved on declarative classes.
    meta: Mapped[dict[str, Any]] = mapped_column("metadata", JSONText())
    created_at: Mapped[float] = mapped_column(REAL)


class Edge(Base):
    __tablename__ = "edges"
    __table_args__ = (
        PrimaryKeyConstraint("source_id", "destination_id", "relationship"),
        Index("idx_edges_dst", "destination_id", "relationship"),
    )
    source_id: Mapped[str] = mapped_column(Text)
    destination_id: Mapped[str] = mapped_column(Text)
    relationship: Mapped[str] = mapped_column(Text)
    created_at: Mapped[float] = mapped_column(REAL)


class Blob(Base):
    __tablename__ = "blobs"
    content_hash: Mapped[str] = mapped_column(Text, primary_key=True)
    storage_path: Mapped[str] = mapped_column(Text)
    size_bytes: Mapped[int] = mapped_column(Integer)
    mime_type: Mapped[str] = mapped_column(Text)
    created_at: Mapped[float] = mapped_column(REAL)


class Observation(Base):
    __tablename__ = "observations"
    __table_args__ = (Index("idx_obs_target", "engagement_id", "target_id", "status"),)
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    engagement_id: Mapped[str] = mapped_column(Text)
    target_id: Mapped[str | None] = mapped_column(Text)
    task_id: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)  # fact|service|finding|note ...
    statement: Mapped[str] = mapped_column(Text)
    data: Mapped[dict[str, Any]] = mapped_column(JSONText())
    status: Mapped[str] = mapped_column(Text)  # candidate|observed|validated|rejected|superseded
    confidence: Mapped[float | None] = mapped_column(REAL)
    version: Mapped[int] = mapped_column(Integer)
    supersedes_id: Mapped[str | None] = mapped_column(Text)
    author: Mapped[str] = mapped_column(Text)  # runtime|parser|model:<invocation id>|human
    created_at: Mapped[float] = mapped_column(REAL)


class Evidence(Base):
    __tablename__ = "evidence"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    observation_id: Mapped[str] = mapped_column(Text, ForeignKey("observations.id"))
    artifact_id: Mapped[str] = mapped_column(Text)
    selector: Mapped[dict[str, Any]] = mapped_column(JSONText())  # {"lines":[a,b]} | {"bytes":[a,b]}
    excerpt_sha256: Mapped[str] = mapped_column(Text)
    relationship: Mapped[str] = mapped_column(Text)  # supports|contradicts
    created_at: Mapped[float] = mapped_column(REAL)


class Invocation(Base):
    __tablename__ = "invocations"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    task_id: Mapped[str] = mapped_column(Text)
    engagement_id: Mapped[str] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)  # ok|error
    error_kind: Mapped[str | None] = mapped_column(Text)
    context_artifact: Mapped[str | None] = mapped_column(Text)
    response_artifact: Mapped[str | None] = mapped_column(Text)
    session_id: Mapped[str | None] = mapped_column(Text)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[float] = mapped_column(REAL)


class Event(Base):
    """Append-only journal: every state transition and scheduler decision."""

    __tablename__ = "events"
    __table_args__ = (Index("idx_events_task", "task_id"), {"sqlite_autoincrement": True})
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[float] = mapped_column(REAL)
    engagement_id: Mapped[str | None] = mapped_column(Text)
    task_id: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    # Journal payloads keep insertion order, as before the ORM.
    data: Mapped[dict[str, Any]] = mapped_column(JSONText(sort_keys=False))


class ProviderState(Base):
    __tablename__ = "provider_state"
    provider: Mapped[str] = mapped_column(Text, primary_key=True)
    paused_until: Mapped[float | None] = mapped_column(REAL)
    pause_reason: Mapped[str | None] = mapped_column(Text)
