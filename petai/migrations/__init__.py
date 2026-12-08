"""Schema migrations, run by Alembic in-process under the workspace lock.

Workspaces created before Alembic carry ``meta.schema_version`` 1 to 3 and no Alembic
revision. ``upgrade`` brings v1 and v2 up to v3 with the steps those releases used,
stamps the v3 baseline revision, and then applies the Alembic revisions after it.
"""

from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, inspect

from ..db import SCHEMA_VERSION, SchemaError

if TYPE_CHECKING:
    from ..db import Database

BASELINE = "0001"  # schema v3, the last release before Alembic


def _config(connection: Connection | None = None) -> Config:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parent))
    config.attributes["connection"] = connection
    return config


@cache
def head_revision() -> str:
    head = ScriptDirectory.from_config(_config()).get_current_head()
    if head is None:
        message = "no migrations found"
        raise RuntimeError(message)
    return head


def current_revision(connection: Connection) -> str | None:
    return MigrationContext.configure(connection).get_current_revision()


def check_current(db: Database) -> None:
    """Refuse to open a workspace whose schema is not exactly what this release expects."""
    version = db.schema_version()
    with db.read() as session:
        revision = current_revision(session.connection())
    if version == SCHEMA_VERSION and revision == head_revision():
        return
    if version is not None and version > SCHEMA_VERSION:
        message = f"unsupported workspace schema {version}; this application supports {SCHEMA_VERSION}"
        raise SchemaError(message)
    if version == SCHEMA_VERSION:
        message = f"workspace schema revision {revision}; expected {head_revision()}. Run `petai init` to migrate."
    else:
        message = f"workspace schema {version}; expected {SCHEMA_VERSION}. Run `petai init` to migrate."
    raise SchemaError(message)


def upgrade(db: Database) -> None:
    """Create a new workspace's schema, or upgrade an existing one, in one write transaction."""
    version = db.schema_version()
    if version is not None and version not in (1, 2, 3, SCHEMA_VERSION):
        message = f"unsupported workspace schema {version}; this application supports {SCHEMA_VERSION}"
        raise SchemaError(message)
    with db:
        connection = db.session.connection()
        if inspect(connection).has_table("alembic_version"):
            if version != SCHEMA_VERSION:
                message = f"workspace records schema {version} but has Alembic revisions; it was changed by hand"
                raise SchemaError(message)
        else:
            if version in (1, 2):
                _upgrade_legacy(connection, version)
            if version is not None:
                command.stamp(_config(connection), BASELINE)
        revision = current_revision(connection)
        if revision is not None and revision not in _known_revisions():
            message = f"workspace schema revision {revision} is newer than this application"
            raise SchemaError(message)
        command.upgrade(_config(connection), "head")


def _known_revisions() -> set[str]:
    return {rev.revision for rev in ScriptDirectory.from_config(_config()).walk_revisions()}


def _upgrade_legacy(connection: Connection, version: int) -> None:
    """The v1 -> v2 -> v3 steps of the releases before Alembic, unchanged."""
    sql = connection.exec_driver_sql
    if version == 1:
        sql("ALTER TABLE tasks DROP COLUMN model_profile")
        sql("ALTER TABLE invocations DROP COLUMN tier")
        sql(
            "UPDATE tasks SET pending_job=json_remove(pending_job, '$.tier'),"
            " checkpoint=json_remove(checkpoint, '$.affinity_provider')"
        )
        sql("UPDATE meta SET value='2' WHERE key='schema_version'")
        version = 2
    if version == 2:
        sql("ALTER TABLE provider_state DROP COLUMN consecutive_failures")
        sql(
            "UPDATE provider_state SET paused_until=NULL, pause_reason=NULL"
            " WHERE pause_reason LIKE 'circuit open after % consecutive failures'"
        )
        sql("UPDATE meta SET value='3' WHERE key='schema_version'")
