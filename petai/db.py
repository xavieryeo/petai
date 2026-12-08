"""SQLite (WAL) authoritative state store, accessed through SQLAlchemy.

A single asyncio event loop owns the only connection, so it is also the
database write coordinator. Every write that changes lifecycle state goes
through a transaction and appends to the `events` journal.

Every access runs inside a transaction, and the session never begins one by itself:

- ``with db:`` is a write transaction (``BEGIN IMMEDIATE``). It nests.
- ``with db.read():`` is a read snapshot (``BEGIN``). It nests, also inside a write.

A query outside both fails instead of holding a lock open or losing a write. Each
outermost transaction ends with the session cleared: ORM objects loaded in it are
detached snapshots, and the next transaction always reads current rows, including
writes from other processes such as the CLI.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, Self

from sqlalchemy import create_engine, event, inspect, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from .orm import Counter, Event, Meta

# PETAI's schema version, kept in `meta` so that releases from before Alembic refuse
# newer workspaces. Alembic's revision is the authority for what has been applied.
SCHEMA_VERSION = 4


class SchemaError(ValueError):
    """The workspace needs an explicit migration, or a newer application."""


class Database:
    def __init__(self, path: str | Path, *, mode: Literal["ro", "rw", "rwc"] = "rwc"):
        self.path = Path(path)
        self.mode = mode
        # Opened here, so a missing file or bad mode raises sqlite3 errors at once.
        # SQLAlchemy does not manage BEGIN itself: _begin() below chooses the kind.
        conn = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode={mode}", uri=True, isolation_level=None)
        try:
            # Existing opens do not change journal mode or initialize schema.
            if mode == "rwc":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
        except BaseException:
            conn.close()
            raise
        self._dbapi = conn
        # One connection, as before: StaticPool hands every checkout this one.
        self.engine = create_engine(
            "sqlite+pysqlite://", creator=lambda: conn, poolclass=StaticPool, pool_reset_on_return=None
        )
        self._writing = False
        self._depth = 0

        @event.listens_for(self.engine, "begin")
        def _begin(connection) -> None:
            connection.exec_driver_sql("BEGIN IMMEDIATE" if self._writing else "BEGIN")

        self.session = Session(self.engine, autobegin=False, expire_on_commit=False)

    @classmethod
    def open_existing(cls, path: str | Path, *, read_only: bool = False) -> Self:
        db = cls(path, mode="ro" if read_only else "rw")
        try:
            db.validate_schema()
        except BaseException:
            db.close()
            raise
        return db

    # -- transactions ---------------------------------------------------
    def __enter__(self) -> Self:
        if self._depth == 0:
            if self.session.in_transaction():
                message = "cannot start a write transaction inside a read transaction"
                raise RuntimeError(message)
            self._writing = True
            try:
                self.session.begin()
            except BaseException:
                self._writing = False
                raise
        self._depth += 1
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._depth -= 1
        if self._depth == 0:
            try:
                if exc_type:
                    self.session.rollback()
                else:
                    self.session.commit()
            finally:
                self._writing = False
                self.session.expunge_all()

    @contextmanager
    def read(self) -> Generator[Session]:
        """A consistent snapshot for reads; inside a transaction, joins it."""
        if self.session.in_transaction():
            yield self.session
            return
        self.session.begin()
        try:
            yield self.session
        except BaseException:
            self.session.rollback()
            raise
        else:
            self.session.commit()  # ends the snapshot; loaded objects stay readable
        finally:
            self.session.expunge_all()

    # -- shared writes --------------------------------------------------
    def next_id(self, prefix: str) -> str:
        with self:
            counter = self.session.get(Counter, prefix)
            if counter is None:
                counter = Counter(prefix=prefix, value=0)
                self.session.add(counter)
            counter.value += 1
            value = counter.value
        return f"{prefix}-{value:04d}"

    def event(
        self,
        kind: str,
        data: dict[str, Any] | None = None,
        *,
        task_id: str | None = None,
        engagement_id: str | None = None,
    ) -> None:
        with self:
            self.session.add(
                Event(ts=time.time(), engagement_id=engagement_id, task_id=task_id, kind=kind, data=data or {})
            )

    # -- schema ---------------------------------------------------------
    def schema_version(self) -> int | None:
        with self.read() as s:
            if not inspect(s.connection()).has_table("meta"):
                return None
            value = s.scalar(select(Meta.value).where(Meta.key == "schema_version"))
        return int(value) if value is not None else None

    def validate_schema(self) -> None:
        from .migrations import check_current  # noqa: PLC0415 - migrations import this module

        check_current(self)

    def migrate(self) -> None:
        """Create or upgrade the schema. Callers hold the workspace lock."""
        from .migrations import upgrade  # noqa: PLC0415 - migrations import this module

        upgrade(self)

    # -- raw SQL, for tests and diagnostics only ------------------------
    # Application code uses the session. These run on the same connection, so they
    # join an open transaction, and otherwise autocommit each statement.
    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        cur = self._raw().cursor()
        cur.row_factory = sqlite3.Row
        return cur.execute(sql, params)

    def one(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        return self.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        return self.execute(sql, params).fetchall()

    def _raw(self) -> sqlite3.Connection:
        return self._dbapi

    def close(self) -> None:
        self.session.close()
        self.engine.dispose()
        self._dbapi.close()


def dumps(obj: Any) -> str:
    return json.dumps(obj, default=str, sort_keys=True)


def loads(text: str | None, default: Any = None) -> Any:
    if text is None:
        return default
    return json.loads(text)
