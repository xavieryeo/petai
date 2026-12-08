"""Remove the scope time window (not_before / not_after).

Engagement scopes no longer have an authorised time window. Scopes now reject
unknown keys, so the two keys are removed from every stored scope. Removing a
window that was set widens what the engagement allows, so each such change is
journalled as an ``engagement.scope_updated`` event with the old and new scope.
Journal events from before this revision are history and stay unchanged.

Revision ID: 0003
Revises: 0002
"""

import json
import time

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

WINDOW = ("not_before", "not_after")


def upgrade() -> None:
    conn = op.get_bind()
    for eid, text in conn.exec_driver_sql("SELECT id, scope_json FROM engagements").fetchall():
        old = json.loads(text)
        if not any(key in old for key in WINDOW):
            continue
        new = {key: value for key, value in old.items() if key not in WINDOW}
        # Same compact form as pydantic's model_dump_json, which wrote these values.
        conn.exec_driver_sql(
            "UPDATE engagements SET scope_json=? WHERE id=?", (json.dumps(new, separators=(",", ":")), eid)
        )
        if any(old.get(key) is not None for key in WINDOW):
            data = {"old": old, "new": new, "reason": "time window removed by migration 0003"}
            conn.exec_driver_sql(
                "INSERT INTO events(ts, engagement_id, task_id, kind, data) VALUES (?, ?, NULL, ?, ?)",
                (time.time(), eid, "engagement.scope_updated", json.dumps(data)),
            )


def downgrade() -> None:
    # Missing keys meant "no window", so the scopes are already valid for 0002;
    # windows that were removed are recorded in the journal, not restored.
    pass
