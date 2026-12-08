"""Alembic owns the schema from here; record schema version 4.

Releases from before Alembic accept schema versions 1 to 3 only, so they refuse to
open or "re-initialize" a workspace that Alembic manages.

Revision ID: 0002
Revises: 0001
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE meta SET value='4' WHERE key='schema_version'")


def downgrade() -> None:
    op.execute("UPDATE meta SET value='3' WHERE key='schema_version'")
