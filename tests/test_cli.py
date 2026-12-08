import argparse
import json
import tomllib
from contextlib import contextmanager
from pathlib import Path

import pytest
import tomli_w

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
    ("engagement", "create"): ["engagement", "create", "--file", "engagement.toml"],
    ("target", "add"): ["target", "add", "10.0.0.1"],
    ("engagement", "update"): ["engagement", "update", "--file", "engagement.toml"],
}


def engagement_file(path, name="e", **scope):
    """Write a TOML engagement file and return its path as a string."""
    path.write_text(tomli_w.dumps({"name": name, "scope": scope}))
    return str(path)


class Opened(Exception):
    pass


@pytest.fixture
def opened(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    engagement_file(tmp_path / "engagement.toml")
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


def test_engagement_update_without_a_file_is_a_usage_error(workspace, capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--home", str(workspace), "engagement", "update"])
    assert exit_info.value.code == 2
    assert "engagement update requires --file FILE" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["explain", "x"], ["lineage", "x"], ["metrics"], ["export"]])
def test_reporting_commands_are_read_only(opened, argv):
    assert opened(argv) is True


def test_run_opens_writable(opened):
    assert opened(["run", "--fake"]) is False


def test_engagement_show_and_update_through_the_cli(tmp_path, capsys):
    home = tmp_path / "ws"
    initialize_workspace(home)
    path = engagement_file(tmp_path / "acme.toml", name="acme", include=["10.0.0.0/24"])
    cli.main(["--home", str(home), "engagement", "create", "--file", path])
    eid = capsys.readouterr().out.strip()

    cli.main(["--home", str(home), "-e", eid, "engagement", "show"])
    shown = json.loads(capsys.readouterr().out)
    assert list(shown) == ["id", "name", "created_at", "scope"]
    assert shown["id"] == eid
    assert shown["name"] == "acme"
    assert shown["scope"]["include"] == ["10.0.0.0/24"]

    engagement_file(tmp_path / "acme.toml", name="acme-q4", include=["10.0.1.0/24"])
    cli.main(["--home", str(home), "-e", eid, "engagement", "update", "--file", path])
    replaced = json.loads(capsys.readouterr().out)
    assert list(replaced) == ["old", "new"]
    assert replaced["old"]["name"] == "acme"
    assert replaced["old"]["scope"]["include"] == ["10.0.0.0/24"]
    assert replaced["new"]["name"] == "acme-q4"
    assert replaced["new"]["scope"]["include"] == ["10.0.1.0/24"]

    cli.main(["--home", str(home), "-e", eid, "engagement", "show"])
    assert json.loads(capsys.readouterr().out)["scope"]["include"] == ["10.0.1.0/24"]

    with open_workspace(home, read_only=True) as ws:
        events = ws.db.all("SELECT kind, data FROM events WHERE kind LIKE 'engagement.%' AND engagement_id=?", (eid,))
    assert [e["kind"] for e in events] == ["engagement.created", "engagement.scope_updated", "engagement.renamed"]
    journalled = json.loads(events[1]["data"])
    assert journalled["old"]["include"] == ["10.0.0.0/24"]
    assert journalled["new"]["include"] == ["10.0.1.0/24"]
    assert json.loads(events[2]["data"]) == {"old": "acme", "new": "acme-q4"}


def test_updating_from_an_unchanged_file_journals_nothing(workspace, tmp_path, capsys):
    path = engagement_file(tmp_path / "acme.toml", name="acme", include=["10.0.0.0/24"])
    cli.main(["--home", str(workspace), "engagement", "create", "--file", path])
    cli.main(["--home", str(workspace), "engagement", "update", "--file", path])
    capsys.readouterr()
    with open_workspace(workspace, read_only=True) as ws:
        kinds = [r["kind"] for r in ws.db.all("SELECT kind FROM events WHERE kind LIKE 'engagement.%'")]
    assert kinds == ["engagement.created"]


def test_example_engagement_file_is_valid(workspace, capsys):
    example = Path(__file__).parents[1] / "examples" / "engagement.toml"
    cli.main(["--home", str(workspace), "engagement", "create", "--file", str(example)])
    cli.main(["--home", str(workspace), "engagement", "show"])
    shown = json.loads(capsys.readouterr().out.split("\n", 1)[1])
    assert shown["name"] == "lab"
    assert "nikto" in shown["scope"]["approval_required"]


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


def test_engagement_create_without_a_file_is_a_usage_error(workspace, capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--home", str(workspace), "engagement", "create"])
    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert "usage:" in err
    assert "engagement create requires --file FILE" in err
    assert _engagements(workspace) == []


@pytest.mark.parametrize(
    ("filename", "content", "message"),
    [
        ("missing.toml", None, "cannot read engagement file"),
        ("bad.toml", 'name = "e"\n[scope\n', "is not valid TOML"),
        ("bad.toml", 'name = "e"\n[scope]\ninclude = "10.0.0.1"\n', "is not a valid engagement"),
        ("bad.toml", '[scope]\ninclude = ["10.0.0.0/24"]\n', "is not a valid engagement"),
        # A misspelt key must not be ignored: "exlude" would leave a host in scope.
        ("bad.toml", 'name = "e"\n[scope]\nexlude = ["10.0.0.1"]\n', "Extra inputs are not permitted"),
        ("old.toml", 'name = "e"\n[scope]\nnot_after = 1.0\n', "Extra inputs are not permitted"),
        ("scope.json", '{"include": ["10.0.0.0/24"]}', "engagement files are TOML now"),
    ],
)
def test_bad_engagement_file_is_reported_without_writing(workspace, tmp_path, capsys, filename, content, message):
    path = tmp_path / filename
    if content is not None:
        path.write_text(content)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--home", str(workspace), "engagement", "create", "--file", str(path)])
    assert exit_info.value.code == 1
    err = capsys.readouterr().err
    assert message in err
    assert "Traceback" not in err
    assert _engagements(workspace) == []


def test_bad_engagement_file_leaves_the_engagement_unchanged(workspace, tmp_path, capsys):
    good = engagement_file(tmp_path / "good.toml", include=["10.0.0.0/24"])
    cli.main(["--home", str(workspace), "engagement", "create", "--file", good])
    eid = capsys.readouterr().out.strip()
    bad = tmp_path / "bad.toml"
    bad.write_text("[scope\n")
    with pytest.raises(SystemExit):
        cli.main(["--home", str(workspace), "-e", eid, "engagement", "update", "--file", str(bad)])
    capsys.readouterr()
    cli.main(["--home", str(workspace), "-e", eid, "engagement", "show"])
    assert json.loads(capsys.readouterr().out)["scope"]["include"] == ["10.0.0.0/24"]


@pytest.mark.parametrize(
    "argv",
    [
        ["engagement", "show"],
        ["engagement", "update", "--file", "FILE"],
        ["target", "list"],
        ["target", "add", "10.0.0.1"],
        ["task", "list"],
        ["task", "add", "--objective", "x"],
        ["obs", "list"],
        ["export", "--out", "EXPORT"],
    ],
)
def test_unknown_engagement_is_reported_and_nothing_is_written(workspace, tmp_path, capsys, argv):
    path = engagement_file(tmp_path / "engagement.toml", include=["10.0.0.0/8"])
    export_dir = tmp_path / "export"
    argv = [{"FILE": path, "EXPORT": str(export_dir)}.get(a, a) for a in argv]
    cli.main(["--home", str(workspace), "engagement", "create", "--file", path])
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
    path = engagement_file(tmp_path / "engagement.toml")
    (workspace / "petai.toml").write_text("this is = = broken\n")
    cli.main(["--home", str(workspace), "engagement", "create", "--file", path])
    cli.main(["--home", str(workspace), "engagement", "list"])
    assert len(json.loads(capsys.readouterr().out.split("\n", 1)[1])) == 1
    with pytest.raises(tomllib.TOMLDecodeError):
        cli.main(["--home", str(workspace), "run", "--fake"])
