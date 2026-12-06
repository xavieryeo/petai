import sqlite3

import pytest
from conftest import scope

from petai import bootstrap
from petai.artifacts import ArtifactStore
from petai.cli import main
from petai.config import Config
from petai.db import Database, SchemaError
from petai.engagements import EngagementService
from petai.provider_state import ProviderStateStore
from petai.tasks import TaskRegistry
from petai.workspace import initialize_workspace, open_workspace


def test_missing_workspace_open_does_not_create_anything(tmp_path):
    home = tmp_path / "missing"
    with pytest.raises(FileNotFoundError), open_workspace(home):
        pytest.fail("missing workspace opened")
    assert not home.exists()
    with pytest.raises(sqlite3.OperationalError):
        Database.open_existing(tmp_path / "missing.db")
    assert not (tmp_path / "missing.db").exists()


def test_read_only_open_validates_without_migrating_and_closes(tmp_path):
    home = tmp_path / "workspace ?# with spaces"
    initialize_workspace(home)
    with open_workspace(home, read_only=True) as ws:
        db = ws.db
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("INSERT INTO counters VALUES ('TEST', 1)")
        ArtifactStore(db, home / "unused-artifacts")
        assert not (home / "unused-artifacts").exists()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        db.one("SELECT 1")
    with open_workspace(home) as ws:
        ws.db.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
    before = (home / "state.db").read_bytes()
    with pytest.raises(SchemaError, match="petai init"), open_workspace(home, read_only=True):
        pytest.fail("incompatible schema opened")
    assert (home / "state.db").read_bytes() == before


def test_future_schema_is_not_modified_by_initializer(tmp_path):
    initialize_workspace(tmp_path)
    with open_workspace(tmp_path) as ws:
        ws.db.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
    before = (tmp_path / "state.db").read_bytes()
    with pytest.raises(SchemaError, match="unsupported"):
        initialize_workspace(tmp_path)
    assert (tmp_path / "state.db").read_bytes() == before


def test_commands_only_construct_their_dependencies_and_close_databases(tmp_path, monkeypatch, capsys):
    def forbidden(*_args, **_kwargs):
        pytest.fail("administrative command constructed execution services")

    for name in ("ResourceGovernor", "ModelRouter", "Executor", "ContextResolver", "ProviderRegistry", "Scheduler"):
        monkeypatch.setattr(bootstrap, name, forbidden)
    home_args = ["--home", str(tmp_path)]
    main([*home_args, "init"])
    with open_workspace(tmp_path) as ws:
        EngagementService(ws.db).create_engagement("test", scope())
        ProviderStateStore(ws.db).pause_provider("claude", 3600, "test")
    monkeypatch.setattr(Database, "init_schema", forbidden)
    opened, modes = [], []
    original = Database.__init__

    def record_open(self, *args, **kw):
        original(self, *args, **kw)
        opened.append(self)
        modes.append(kw["mode"])

    monkeypatch.setattr(Database, "__init__", record_open)
    for command in (
        ["engagement", "list"],
        ["engagement", "scope"],
        ["target", "list"],
        ["task", "list"],
        ["approvals", "list"],
        ["obs", "list"],
        ["metrics"],
        ["provider", "status"],
        ["explain", "TASK-0001"],
        ["lineage", "TASK-0001"],
        ["export"],
    ):
        main([*home_args, *command])
    assert all(mode == "ro" for mode in modes)
    main([*home_args, "provider", "resume", "claude"])
    assert modes[-1] == "rw"
    with pytest.raises(KeyError):
        main([*home_args, "task", "show", "missing"])
    for db in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            db.one("SELECT 1")
    with open_workspace(tmp_path, read_only=True) as ws:
        assert not ProviderStateStore(ws.db).provider_paused("claude")[0]
    assert "initialised" in capsys.readouterr().out


def test_fake_configuration_is_resolved_before_composition(tmp_path):
    initialize_workspace(tmp_path)
    with open_workspace(tmp_path) as ws:
        original = ws.config.model_dump()
        scheduler = bootstrap.build_scheduler(ws, fake=True)
        assert ws.config.model_dump() == original == Config().model_dump()
        assert scheduler.router.candidates()[0].model == "fake"
        assert scheduler.governor.providers["fake"].model == "fake"
        assert scheduler.governor.provider_state.db is ws.db
        assert scheduler.jobs.tasks is scheduler.tasks
        assert scheduler.jobs.authorization.tasks is scheduler.tasks
        assert scheduler.tasks.db is ws.db
        # The composition function takes a workspace; its children do not.
        assert not hasattr(scheduler, "workspace")
        assert not hasattr(ws, "scheduler")


def test_database_closed_when_command_body_raises(tmp_path, monkeypatch):
    initialize_workspace(tmp_path)
    databases = []
    original = TaskRegistry.list

    def fail(self, **kw):
        databases.append(self.db)
        original(self, **kw)
        message = "query failed"
        raise RuntimeError(message)

    with open_workspace(tmp_path) as ws:
        EngagementService(ws.db).create_engagement("test", scope())
    monkeypatch.setattr(TaskRegistry, "list", fail)
    with pytest.raises(RuntimeError, match="query failed"):
        main(["--home", str(tmp_path), "task", "list"])
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        databases[0].one("SELECT 1")
