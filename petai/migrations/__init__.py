"""Schema migrations, run by Alembic in-process under the workspace lock."""

from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection

from ..db import SchemaError

if TYPE_CHECKING:
    from ..db import Database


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
    with db.read() as session:
        revision = current_revision(session.connection())
    if revision == head_revision():
        return
    if revision is not None and revision not in _known_revisions():
        message = f"workspace schema revision {revision} is newer than this application"
    else:
        message = f"workspace schema revision {revision}; expected {head_revision()}. Run `petai init` to migrate."
    raise SchemaError(message)


def upgrade(db: Database) -> None:
    """Create a new workspace's schema, or upgrade an existing one, in one write transaction."""
    with db:
        connection = db.session.connection()
        revision = current_revision(connection)
        if revision is not None and revision not in _known_revisions():
            message = f"workspace schema revision {revision} is newer than this application"
            raise SchemaError(message)
        command.upgrade(_config(connection), "head")


def _known_revisions() -> set[str]:
    return {rev.revision for rev in ScriptDirectory.from_config(_config()).walk_revisions()}
