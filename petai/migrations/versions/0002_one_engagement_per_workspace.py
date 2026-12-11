"""A workspace holds one engagement; engagements are no longer archived.

Finishing an engagement now means destroying its workspace, so the
``archived_at`` column goes. A workspace with more than one engagement is
refused, unchanged: keep the one you need with the previous release
(``petai -e ENG engagement delete --purge --yes`` for each of the others), or
move each engagement into its own workspace, then run ``petai init`` again.

Revision ID: 0002
Revises: 0001
"""

from alembic import op

from petai.db import SchemaError

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    engagements = conn.exec_driver_sql("SELECT id, name FROM engagements ORDER BY created_at").fetchall()
    if len(engagements) > 1:
        listed = ", ".join(f"{eid} ({name})" for eid, name in engagements)
        message = (
            f"this workspace has {len(engagements)} engagements ({listed}); a workspace now holds one. "
            "With the previous PETAI release, purge the ones you no longer need "
            "(`petai -e ENG engagement delete --purge --yes`), then run `petai init` again. Nothing was changed."
        )
        raise SchemaError(message)
    # Not batch mode: rebuilding the table would drop it, which SQLite refuses while
    # targets and tasks refer to it. A plain DROP COLUMN leaves the table in place.
    op.execute("ALTER TABLE engagements DROP COLUMN archived_at")


def downgrade() -> None:
    op.execute("ALTER TABLE engagements ADD COLUMN archived_at REAL")
