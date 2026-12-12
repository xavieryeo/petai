"""Add ``because`` column to executions for decision-trail recording.

The column stores the agent's one-line rationale for why it chose to run
this command, as reported in the ``because`` field of the investigate
action.  NULL for pre-existing rows and for deterministic (non-agent)
executions.

The ``prompted_by`` edge type is validated only at the graph level (the
``RELATIONSHIPS`` set in ``artifacts.py``); edges live in the existing
``edges`` table and need no schema change.

Revision ID: 0003
Revises: 0002
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    cols = [r[1] for r in conn.exec_driver_sql("PRAGMA table_info(executions)").fetchall()]
    if "because" not in cols:
        op.execute("ALTER TABLE executions ADD COLUMN because TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE executions DROP COLUMN because")
