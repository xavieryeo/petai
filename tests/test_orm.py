"""The database layer: transaction rules, migrations, and the models matching the schema."""

import importlib.util
import re
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.exc import InvalidRequestError

from petai.db import SCHEMA_VERSION, Database, SchemaError
from petai.migrations import BASELINE, head_revision
from petai.orm import Base, Engagement
from petai.workspace import initialize_workspace, open_workspace

PACKAGE = Path(__file__).parents[1] / "petai"


def _schema_v3() -> str:
    """The frozen DDL of the last release before Alembic, from the baseline revision."""
    path = PACKAGE / "migrations" / "versions" / "0001_schema_v3.py"
    spec = importlib.util.spec_from_file_location("baseline", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SCHEMA_V3


def _engagement(db, eid="ENG-0001", name="e"):
    with db:
        db.session.add(Engagement(id=eid, name=name, scope_json="{}", created_at=0.0))


def test_models_match_the_migrated_schema(tmp_path):
    initialize_workspace(tmp_path)
    with open_workspace(tmp_path, read_only=True) as ws, ws.db.read() as s:
        context = MigrationContext.configure(
            s.connection(), opts={"compare_type": True, "compare_server_default": True}
        )
        diffs = compare_metadata(context, Base.metadata)
    # SQLite lets a non-INTEGER PRIMARY KEY hold NULL unless declared NOT NULL, which
    # the v3 schema never did. The ORM never writes a NULL key; nothing else may differ.
    unexpected = [d for d in diffs if not (isinstance(d, list) and d[0][0] == "modify_nullable" and d[0][3] in _pks())]
    assert unexpected == []


def _pks() -> set[str]:
    return {col.name for table in Base.metadata.tables.values() for col in table.primary_key.columns}


def test_application_code_uses_the_orm_not_raw_sql():
    raw = re.compile(r"\b_?db\.(one|all|execute)\(")
    offenders = [
        f"{path.relative_to(PACKAGE)}:{n}"
        for path in PACKAGE.rglob("*.py")
        if path.name != "db.py"
        for n, line in enumerate(path.read_text().splitlines(), 1)
        if raw.search(line)
    ]
    assert offenders == []


def test_every_access_needs_a_transaction(tmp_path):
    db = Database(tmp_path / "petai.db")
    db.migrate()
    with pytest.raises(InvalidRequestError, match=r"[Aa]utobegin"):
        db.session.get(Engagement, "ENG-0001")
    with db.read(), pytest.raises(RuntimeError, match="inside a read transaction"), db:
        pytest.fail("write began inside a read")
    db.close()


def test_writes_nest_and_roll_back_as_one(tmp_path):
    db = Database(tmp_path / "petai.db")
    db.migrate()

    def write_then_fail() -> None:
        with db:
            _engagement(db)
            with db:
                db.event("nested")
            raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        write_then_fail()
    with db.read() as s:
        assert s.get(Engagement, "ENG-0001") is None
    assert db.one("SELECT COUNT(*) n FROM events")["n"] == 0
    db.close()


def test_each_transaction_reads_current_rows_from_other_connections(tmp_path):
    scheduler = Database(tmp_path / "petai.db")
    scheduler.migrate()
    cli = Database.open_existing(tmp_path / "petai.db")
    _engagement(scheduler)
    with scheduler.read() as s:
        before = s.get(Engagement, "ENG-0001")
    with cli:
        cli.session.get(Engagement, "ENG-0001").name = "renamed by the CLI"
    with scheduler.read() as s:
        assert s.get(Engagement, "ENG-0001").name == "renamed by the CLI"
    assert before.name == "e"  # objects from an ended transaction are snapshots
    scheduler.close()
    cli.close()


def test_read_only_workspace_reads_but_refuses_writes(tmp_path):
    initialize_workspace(tmp_path)
    with open_workspace(tmp_path, read_only=True) as ws:
        with ws.db.read() as s:
            assert s.get(Engagement, "x") is None
        with pytest.raises(Exception, match="readonly"):
            _engagement(ws.db)


def _pre_alembic_v3(home: Path) -> None:
    home.mkdir()
    db = Database(home / "petai.db")
    db.execute("BEGIN")
    for statement in _schema_v3().split(";"):
        if statement.strip():
            db.execute(statement)
    db.execute("INSERT INTO meta VALUES ('schema_version', '3')")
    db.execute("INSERT INTO engagements VALUES ('ENG-0001', 'kept', '{}', 1.0)")
    db.execute("COMMIT")
    db.close()


def test_pre_alembic_v3_workspace_is_handed_to_alembic(tmp_path):
    home = tmp_path / "ws"
    _pre_alembic_v3(home)
    with pytest.raises(SchemaError, match="schema 3; expected 4"), open_workspace(home):
        pytest.fail("pre-Alembic workspace opened without migrating")
    initialize_workspace(home)
    initialize_workspace(home)  # idempotent
    with open_workspace(home, read_only=True) as ws:
        assert ws.db.schema_version() == SCHEMA_VERSION == 4
        assert ws.db.one("SELECT version_num FROM alembic_version")[0] == head_revision()
        assert ws.db.one("SELECT name FROM engagements")["name"] == "kept"
        assert ws.db.one("PRAGMA integrity_check")[0] == "ok"


def test_unknown_alembic_revision_is_refused_unchanged(tmp_path):
    initialize_workspace(tmp_path)
    with open_workspace(tmp_path) as ws:
        ws.db.execute("UPDATE alembic_version SET version_num='9999'")
    before = (tmp_path / "petai.db").read_bytes()
    with pytest.raises(SchemaError, match="newer than this application"):
        initialize_workspace(tmp_path)
    with pytest.raises(SchemaError, match="petai init"), open_workspace(tmp_path, read_only=True):
        pytest.fail("unknown revision opened")
    assert (tmp_path / "petai.db").read_bytes() == before


def test_hand_edited_schema_version_is_refused(tmp_path):
    initialize_workspace(tmp_path)
    with open_workspace(tmp_path) as ws:
        ws.db.execute("UPDATE meta SET value='3' WHERE key='schema_version'")
    with pytest.raises(SchemaError, match="changed by hand"):
        initialize_workspace(tmp_path)


def test_baseline_is_the_first_revision():
    from alembic.script import ScriptDirectory  # noqa: PLC0415

    from petai.migrations import _config  # noqa: PLC0415

    script = ScriptDirectory.from_config(_config())
    assert script.get_base() == BASELINE
    assert script.get_current_head() == head_revision()


def test_changing_a_dict_from_to_dict_and_assigning_it_back_is_saved(tmp_path):
    # SQLAlchemy does not track in-place changes to JSON values: editing an attribute's
    # own dict and assigning it back records no change, and the UPDATE is skipped.
    # to_dict() hands out copies so callers can edit and pass values back safely.
    from conftest import make_case, scope  # noqa: PLC0415

    from petai.models import TaskSpec  # noqa: PLC0415
    from petai.orm import Task  # noqa: PLC0415

    case, _ = make_case(tmp_path)
    tid = case.tasks.create(case.create_engagement("e", scope()), TaskSpec(type="test.noop", objective="x"))
    with case.db:
        task = case.db.session.get(Task, tid)
        usage = task.to_dict()["usage"]
        usage["retries"] += 1
        task.usage = usage
    assert case.tasks.get(tid)["usage"]["retries"] == 1
