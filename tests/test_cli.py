import argparse
import json
import tomllib
from contextlib import contextmanager

import pytest

from petai import cli
from petai.engagements import EngagementService
from petai.policy import Scope
from petai.workspace import initialize_workspace, open_workspace

# Every subcommand action, and whether it may write to the database.
ACCESS = {
    ("engagement", "create"): "write",
    ("engagement", "list"): "read",
    ("engagement", "show"): "read",
    ("engagement", "update"): "write",
    ("target", "add"): "write",
    ("target", "list"): "read",
    ("task", "add"): "write",
    ("task", "cancel"): "write",
    ("task", "list"): "read",
    ("task", "show"): "read",
    ("approvals", "approve"): "write",
    ("approvals", "deny"): "write",
    ("approvals", "list"): "read",
    ("obs", "review"): "write",
    ("obs", "validate"): "write",
    ("obs", "reject"): "write",
    ("obs", "list"): "read",
    ("obs", "show"): "read",
    ("provider", "resume"): "write",
    ("provider", "status"): "read",
}

ARGV = {
    ("engagement", "create"): ["engagement", "create", "--scope", "scope.json"],
    ("target", "add"): ["target", "add", "10.0.0.1"],
    ("engagement", "update"): ["engagement", "update", "--scope", "scope.json"],
}


class Opened(Exception):
    pass


@pytest.fixture
def opened(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scope.json").write_text("{}")
    modes = []

    @contextmanager
    def record(_home, *, read_only=False):
        modes.append(read_only)
        raise Opened
        yield

    monkeypatch.setattr(cli, "open_workspace", record)

    def run(argv):
        modes.clear()
        with pytest.raises(Opened):
            cli.main(argv)
        assert len(modes) == 1
        return modes[0]

    return run


def _parser_actions():
    parser = cli.build_parser()
    subparsers = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    for name, sub in subparsers.choices.items():
        for action in sub._actions:
            if action.dest == "action":
                for choice in action.choices:
                    yield name, choice


def test_every_cli_action_is_classified():
    assert set(_parser_actions()) == set(ACCESS)


@pytest.mark.parametrize(("command", "access"), sorted(ACCESS.items()))
def test_action_opens_the_database_only_as_writable_as_it_needs(opened, command, access):
    argv = ARGV.get(command, list(command))
    assert opened(argv) is (access == "read")


def test_engagement_update_without_scope_is_a_usage_error(workspace, capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--home", str(workspace), "engagement", "update"])
    assert exit_info.value.code == 2
    assert "engagement update requires --scope FILE" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["explain", "x"], ["lineage", "x"], ["metrics"], ["export"]])
def test_reporting_commands_are_read_only(opened, argv):
    assert opened(argv) is True


def test_run_opens_writable(opened):
    assert opened(["run", "--fake"]) is False


def test_engagement_show_and_update_through_the_cli(tmp_path, capsys):
    home = tmp_path / "ws"
    initialize_workspace(home)
    scope_file = tmp_path / "scope.json"
    scope_file.write_text(json.dumps({"include": ["10.0.0.0/24"]}))
    cli.main(["--home", str(home), "engagement", "create", "--scope", str(scope_file)])
    eid = capsys.readouterr().out.strip()

    cli.main(["--home", str(home), "-e", eid, "engagement", "show"])
    shown = json.loads(capsys.readouterr().out)
    assert list(shown) == ["id", "name", "created_at", "scope"]
    assert shown["id"] == eid
    assert shown["scope"]["include"] == ["10.0.0.0/24"]

    scope_file.write_text(json.dumps({"include": ["10.0.1.0/24"]}))
    cli.main(["--home", str(home), "-e", eid, "engagement", "update", "--scope", str(scope_file)])
    replaced = json.loads(capsys.readouterr().out)
    assert list(replaced) == ["old", "new"]
    assert replaced["old"]["include"] == ["10.0.0.0/24"]
    assert replaced["new"]["include"] == ["10.0.1.0/24"]

    cli.main(["--home", str(home), "-e", eid, "engagement", "show"])
    assert json.loads(capsys.readouterr().out)["scope"]["include"] == ["10.0.1.0/24"]

    with open_workspace(home, read_only=True) as ws:
        events = ws.db.all("SELECT data FROM events WHERE kind='engagement.scope_updated' AND engagement_id=?", (eid,))
    assert len(events) == 1
    journalled = json.loads(events[0]["data"])
    assert journalled["old"]["include"] == ["10.0.0.0/24"]
    assert journalled["new"]["include"] == ["10.0.1.0/24"]


def test_updating_an_unknown_engagement_writes_nothing(workspace):
    with open_workspace(workspace) as ws:
        with pytest.raises(KeyError):
            EngagementService(ws.db).update_scope("ENG-9999", Scope())
        assert ws.db.all("SELECT * FROM events WHERE kind='engagement.scope_updated'") == []


@pytest.fixture
def workspace(tmp_path):
    home = tmp_path / "ws"
    initialize_workspace(home)
    return home


def _engagements(home):
    with open_workspace(home, read_only=True) as ws:
        return ws.db.all("SELECT id FROM engagements")


def test_engagement_create_without_scope_is_a_usage_error(workspace, capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--home", str(workspace), "engagement", "create"])
    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert "usage:" in err
    assert "engagement create requires --scope FILE" in err
    assert _engagements(workspace) == []


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (None, "cannot read scope file"),
        ("{bad", "is not valid JSON"),
        ('{"include": "10.0.0.1"}', "is not a valid scope"),
    ],
)
def test_bad_scope_file_is_reported_without_writing(workspace, tmp_path, capsys, content, message):
    scope_file = tmp_path / "scope.json"
    if content is not None:
        scope_file.write_text(content)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--home", str(workspace), "engagement", "create", "--scope", str(scope_file)])
    assert exit_info.value.code == 1
    err = capsys.readouterr().err
    assert message in err
    assert "Traceback" not in err
    assert _engagements(workspace) == []


def test_bad_scope_file_leaves_the_existing_scope_unchanged(workspace, tmp_path, capsys):
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"include": ["10.0.0.0/24"]}))
    cli.main(["--home", str(workspace), "engagement", "create", "--scope", str(good)])
    eid = capsys.readouterr().out.strip()
    bad = tmp_path / "bad.json"
    bad.write_text("{bad")
    with pytest.raises(SystemExit):
        cli.main(["--home", str(workspace), "-e", eid, "engagement", "update", "--scope", str(bad)])
    capsys.readouterr()
    cli.main(["--home", str(workspace), "-e", eid, "engagement", "show"])
    assert json.loads(capsys.readouterr().out)["scope"]["include"] == ["10.0.0.0/24"]


@pytest.mark.parametrize(
    "argv",
    [
        ["engagement", "show"],
        ["engagement", "update", "--scope", "SCOPE"],
        ["target", "list"],
        ["target", "add", "10.0.0.1"],
        ["task", "list"],
        ["task", "add", "--objective", "x"],
        ["obs", "list"],
        ["export", "--out", "EXPORT"],
    ],
)
def test_unknown_engagement_is_reported_and_nothing_is_written(workspace, tmp_path, capsys, argv):
    scope_file = tmp_path / "scope.json"
    scope_file.write_text(json.dumps({"include": ["10.0.0.0/8"]}))
    export_dir = tmp_path / "export"
    argv = [{"SCOPE": str(scope_file), "EXPORT": str(export_dir)}.get(a, a) for a in argv]
    cli.main(["--home", str(workspace), "engagement", "create", "--scope", str(scope_file)])
    capsys.readouterr()
    with open_workspace(workspace, read_only=True) as ws:
        before = ws.db.one("SELECT COUNT(*) n FROM events")["n"]

    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--home", str(workspace), "-e", "ENG-9999", *argv])

    assert exit_info.value.code == "no engagement ENG-9999; see `petai engagement list`"
    assert "Traceback" not in capsys.readouterr().err
    with open_workspace(workspace, read_only=True) as ws:
        assert ws.db.one("SELECT COUNT(*) n FROM events")["n"] == before
    assert not export_dir.exists()


def test_only_scheduling_reads_the_config(workspace, tmp_path, capsys):
    scope_file = tmp_path / "scope.json"
    scope_file.write_text("{}")
    (workspace / "petai.toml").write_text("this is = = broken\n")
    cli.main(["--home", str(workspace), "engagement", "create", "--scope", str(scope_file)])
    cli.main(["--home", str(workspace), "engagement", "list"])
    assert len(json.loads(capsys.readouterr().out.split("\n", 1)[1])) == 1
    with pytest.raises(tomllib.TOMLDecodeError):
        cli.main(["--home", str(workspace), "run", "--fake"])
