import argparse
import json
from contextlib import contextmanager

import pytest

from petai import cli
from petai.workspace import initialize_workspace

# Every subcommand action, and whether it may write to the database.
ACCESS = {
    ("engagement", "create"): "write",
    ("engagement", "list"): "read",
    ("engagement", "scope"): "read",  # writes only with --scope; see below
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
}


class Opened(Exception):
    pass


@pytest.fixture
def opened(monkeypatch):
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


def test_engagement_scope_writes_only_with_a_scope_file(opened):
    assert opened(["engagement", "scope"]) is True
    assert opened(["engagement", "scope", "--scope", "scope.json"]) is False


@pytest.mark.parametrize("argv", [["explain", "x"], ["lineage", "x"], ["metrics"], ["export"]])
def test_reporting_commands_are_read_only(opened, argv):
    assert opened(argv) is True


def test_run_opens_writable(opened):
    assert opened(["run", "--fake"]) is False


def test_engagement_scope_shows_and_updates_through_the_cli(tmp_path, capsys):
    home = tmp_path / "ws"
    initialize_workspace(home)
    scope_file = tmp_path / "scope.json"
    scope_file.write_text(json.dumps({"include": ["10.0.0.0/24"]}))
    cli.main(["--home", str(home), "engagement", "create", "--scope", str(scope_file)])
    eid = capsys.readouterr().out.strip()

    cli.main(["--home", str(home), "-e", eid, "engagement", "scope"])
    assert json.loads(capsys.readouterr().out)["include"] == ["10.0.0.0/24"]

    scope_file.write_text(json.dumps({"include": ["10.0.1.0/24"]}))
    cli.main(["--home", str(home), "-e", eid, "engagement", "scope", "--scope", str(scope_file)])
    assert json.loads(capsys.readouterr().out)["include"] == ["10.0.1.0/24"]
