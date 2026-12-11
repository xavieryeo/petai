"""Migration 0002: a workspace holds one engagement."""

import pytest

from petai.db import Database, SchemaError
from petai.engagements import EngagementService
from petai.workspace import initialize_workspace, open_workspace


def _at_revision_0001(home, engagements):
    """A workspace as revision 0001 left it: engagements could be archived, and there could be several."""
    initialize_workspace(home)
    with open_workspace(home) as ws:
        ws.db.execute("ALTER TABLE engagements ADD COLUMN archived_at REAL")
        ws.db.execute("UPDATE alembic_version SET version_num='0001'")
        for n, (eid, archived_at) in enumerate(engagements, 1):
            ws.db.execute(
                "INSERT INTO engagements(id, name, scope_json, created_at, archived_at) VALUES (?, ?, '{}', 1.0, ?)",
                (eid, eid.lower(), archived_at),
            )
            # Rows that refer to the engagement, as every real workspace has.
            ws.db.execute(
                "INSERT INTO targets(id, engagement_id, name, address, weight, created_at)"
                " VALUES (?, ?, 'host', '10.0.0.5', 1, 1.0)",
                (f"TGT-{n:04d}", eid),
            )


def test_a_workspace_with_several_engagements_is_refused_unchanged(tmp_path):
    _at_revision_0001(tmp_path, [("ENG-0001", None), ("ENG-0002", 5.0)])
    with pytest.raises(SchemaError, match=r"has 2 engagements \(ENG-0001 \(eng-0001\), ENG-0002 \(eng-0002\)\)"):
        initialize_workspace(tmp_path)
    db = Database(tmp_path / "petai.db", mode="ro")
    try:
        assert db.one("SELECT version_num FROM alembic_version")[0] == "0001"
        assert "archived_at" in [r["name"] for r in db.all("PRAGMA table_info(engagements)")]
        assert [tuple(r) for r in db.all("SELECT id, archived_at FROM engagements ORDER BY id")] == [
            ("ENG-0001", None),
            ("ENG-0002", 5.0),
        ]
    finally:
        db.close()


def test_a_single_engagement_upgrades_even_if_it_was_archived(tmp_path):
    _at_revision_0001(tmp_path, [("ENG-0001", 5.0)])
    with pytest.raises(SchemaError, match="expected 0002"), open_workspace(tmp_path):
        pytest.fail("workspace at 0001 opened without migrating")
    initialize_workspace(tmp_path)
    with open_workspace(tmp_path, read_only=True) as ws:
        columns = [r["name"] for r in ws.db.all("PRAGMA table_info(engagements)")]
        assert "archived_at" not in columns
        assert EngagementService(ws.db).current_id() == "ENG-0001"
        assert [r["engagement_id"] for r in ws.db.all("SELECT engagement_id FROM targets")] == ["ENG-0001"]
        assert ws.db.one("PRAGMA integrity_check")[0] == "ok"
        assert ws.db.all("PRAGMA foreign_key_check") == []


def test_an_empty_workspace_upgrades(tmp_path):
    _at_revision_0001(tmp_path, [])
    initialize_workspace(tmp_path)
    with open_workspace(tmp_path, read_only=True) as ws:
        assert EngagementService(ws.db).current_id() is None
