import argparse
import json
import tomllib
from contextlib import contextmanager

import pytest
import tomli_w

from petai import cli
from petai.engagements import EngagementService, engagement_template
from petai.run_lock import workspace_lock
from petai.workspace import initialize_workspace, open_workspace

# Every subcommand action, and whether it may write to the database.
ACCESS = {
    ("scope", "show"): "read",
    ("scope", "update"): "write",
    ("target", "add"): "write",
    ("target", "list"): "read",
    ("task", "add"): "write",
    ("task", "cancel"): "write",
    ("task", "list"): "read",
    ("task", "show"): "read",
    ("obs", "review"): "write",
    ("obs", "validate"): "write",
    ("obs", "reject"): "write",
    ("obs", "list"): "read",
    ("obs", "show"): "read",
    ("provider", "resume"): "write",
    ("provider", "status"): "read",
}

ARGV = {
    ("scope", "update"): ["scope", "update", "--file", "engagement.toml"],
    ("target", "add"): ["target", "add", "10.0.0.1"],
}

HINT = "petai template --file FILE"


def engagement_file(path, name="e", **scope):
    """Write a TOML engagement file and return its path as a string."""
    scope = scope or {"include": ["10.0.0.0/8"]}
    path.write_text(tomli_w.dumps({"name": name, "scope": scope}))
    return str(path)


@pytest.fixture
def workspace(tmp_path, capsys):
    """A workspace with its engagement, made the way people make one."""
    home = tmp_path / "ws"
    cli.main(["init", str(home), "--file", engagement_file(tmp_path / "engagement.toml")])
    capsys.readouterr()
    return home


def _rows(home, table):
    with open_workspace(home, read_only=True) as ws:
        return ws.db.all(f"SELECT * FROM {table}")  # noqa: S608 - test helper, fixed table names


def _engagement_events(home):
    with open_workspace(home, read_only=True) as ws:
        return [r["kind"] for r in ws.db.all("SELECT kind FROM events WHERE kind LIKE 'engagement.%' ORDER BY seq")]


# -- read/write classification ----------------------------------------------------
class Opened(Exception):
    pass


@pytest.fixture
def opened(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    engagement_file(tmp_path / "engagement.toml", name="changed")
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
            cli.main(["--home", str(tmp_path), *argv])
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
    assert opened(ARGV.get(command, list(command))) is (access == "read")


@pytest.mark.parametrize("argv", [["explain", "x"], ["lineage", "x"], ["metrics"], ["export"]])
def test_reporting_commands_are_read_only(opened, argv):
    assert opened(argv) is True


def test_run_opens_writable(opened):
    assert opened(["run", "--fake"]) is False


# -- the workflow ------------------------------------------------------------------
def test_template_init_target_scope_destroy(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cli.main(["template", "--file", "acme.toml"])
    template = tomllib.loads((tmp_path / "acme.toml").read_text())
    (tmp_path / "acme.toml").write_text(tomli_w.dumps(template | {"name": "acme-q4"}))

    cli.main(["init", "acme", "--file", "acme.toml"])
    assert "for engagement acme-q4" in capsys.readouterr().out

    monkeypatch.chdir(tmp_path / "acme")  # no --home and no -e from here on
    cli.main(["target", "add", "192.168.2.20"])
    assert capsys.readouterr().out.strip() == "TGT-0001"
    cli.main(["scope", "show"])
    shown = json.loads(capsys.readouterr().out)
    assert list(shown) == ["id", "name", "created_at", "scope"]
    assert shown["name"] == "acme-q4"
    assert shown["scope"]["exclude"] == ["192.168.254.0/24"]

    template["scope"]["include"].append("192.168.4.0/24")
    (tmp_path / "acme.toml").write_text(tomli_w.dumps(template | {"name": "acme-q4-ext"}))
    cli.main(["scope", "update", "--file", "../acme.toml"])
    changed = json.loads(capsys.readouterr().out)
    assert changed["old"]["name"] == "acme-q4"
    assert "192.168.4.0/24" not in changed["old"]["scope"]["include"]
    assert changed["new"]["name"] == "acme-q4-ext"
    assert "192.168.4.0/24" in changed["new"]["scope"]["include"]
    assert _engagement_events(tmp_path / "acme") == [
        "engagement.created",
        "engagement.scope_updated",
        "engagement.renamed",
    ]

    monkeypatch.chdir(tmp_path)
    cli.main(["destroy", "acme", "--yes"])
    assert not (tmp_path / "acme").exists()
    assert (tmp_path / "acme.toml").exists()  # the engagement file is yours


def test_updating_from_an_unchanged_file_journals_nothing(workspace, tmp_path, capsys):
    cli.main(["--home", str(workspace), "scope", "update", "--file", str(tmp_path / "engagement.toml")])
    capsys.readouterr()
    assert _engagement_events(workspace) == ["engagement.created"]


def test_scope_update_without_a_file_is_a_usage_error(workspace, capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--home", str(workspace), "scope", "update"])
    assert exit_info.value.code == 2
    assert "scope update requires --file FILE" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["-e", "ENG-0001", "target", "list"], ["engagement", "list"]])
def test_engagement_ids_and_the_engagement_command_are_gone(argv, capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(argv)
    assert exit_info.value.code == 2
    capsys.readouterr()


# -- finding the workspace -----------------------------------------------------------
def test_commands_find_the_workspace_from_any_folder_inside_it(workspace, monkeypatch, capsys):
    (workspace / "notes" / "day1").mkdir(parents=True)
    monkeypatch.chdir(workspace / "notes" / "day1")
    cli.main(["target", "add", "10.0.0.7"])
    assert capsys.readouterr().out.strip() == "TGT-0001"
    assert [r["address"] for r in _rows(workspace, "targets")] == ["10.0.0.7"]


def test_home_and_environment_override_discovery(workspace, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)  # not inside any workspace
    cli.main(["--home", str(workspace), "target", "add", "10.0.0.1"])
    monkeypatch.setenv("PETAI_HOME", str(workspace))
    cli.main(["target", "add", "10.0.0.2"])
    capsys.readouterr()
    assert len(_rows(workspace, "targets")) == 2


def test_outside_any_workspace_commands_say_how_to_make_one(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PETAI_HOME", raising=False)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["target", "list"])
    assert exit_info.value.code == 1
    assert "no PETAI workspace" in capsys.readouterr().err


# -- init ----------------------------------------------------------------------------
def test_a_new_workspace_needs_its_engagement_file(tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["init", str(tmp_path / "ws")])
    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert "a new workspace needs its engagement" in err
    assert HINT in err
    assert not (tmp_path / "ws").exists()


def test_init_upgrades_an_existing_workspace_without_a_file(workspace, capsys):
    cli.main(["init", str(workspace)])
    assert "is up to date" in capsys.readouterr().out
    assert _engagement_events(workspace) == ["engagement.created"]


def test_a_workspace_holds_one_engagement(workspace, tmp_path, capsys):
    other = engagement_file(tmp_path / "other.toml", name="other")
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["init", str(workspace), "--file", other])
    assert exit_info.value.code == 1
    assert "already has engagement ENG-0001" in capsys.readouterr().err
    assert len(_rows(workspace, "engagements")) == 1


def test_init_adds_the_engagement_to_a_workspace_without_one(tmp_path, capsys):
    home = tmp_path / "ws"
    initialize_workspace(home)  # e.g. upgraded from a release where it had none
    cli.main(["init", str(home), "--file", engagement_file(tmp_path / "e.toml")])
    assert "for engagement e (ENG-0001)" in capsys.readouterr().out


def test_without_an_engagement_commands_say_how_to_add_it(tmp_path):
    home = tmp_path / "ws"
    initialize_workspace(home)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--home", str(home), "target", "list"])
    assert "petai init --file FILE" in str(exit_info.value.code)


def test_workspaces_do_not_nest(workspace, tmp_path, capsys):
    inner = workspace / "inner"
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["init", str(inner), "--file", str(tmp_path / "engagement.toml")])
    assert exit_info.value.code == 1
    assert "is inside workspace" in capsys.readouterr().err
    assert not inner.exists()


# -- engagement files ----------------------------------------------------------------
def test_template_writes_the_file_without_a_workspace(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "open_workspace", lambda *_a, **_k: pytest.fail("template opened a workspace"))
    cli.main(["template", "--file", "acme.toml"])
    assert (tmp_path / "acme.toml").read_text() == engagement_template()
    assert "petai init DIR --file acme.toml" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == [tmp_path / "acme.toml"]


def test_template_never_overwrites(tmp_path, capsys):
    path = tmp_path / "acme.toml"
    path.write_text("real engagement")
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["template", "--file", str(path)])
    assert exit_info.value.code == 1
    assert "already exists" in capsys.readouterr().err
    assert path.read_text() == "real engagement"


def test_template_needs_a_file(capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["template"])
    assert exit_info.value.code == 2
    assert "--file" in capsys.readouterr().err


def _without_comments_reordered(template: str) -> str:
    """The template's engagement written differently: no comments, other key order, extra spacing."""
    data = tomllib.loads(template)
    scope = dict(reversed(list(data["scope"].items())))
    return "\n\n" + tomli_w.dumps({"scope": scope, "name": data["name"]})


def _apply(home, command, path):
    if command == "init":
        return ["init", str(home), "--file", str(path)]
    return ["--home", str(home), "scope", "update", "--file", str(path)]


@pytest.mark.parametrize("command", ["init", "update"])
@pytest.mark.parametrize("variant", ["as written", "rewritten"])
def test_unedited_template_is_refused(workspace, tmp_path, capsys, command, variant):
    template = engagement_template()
    path = tmp_path / "template.toml"
    path.write_text(template if variant == "as written" else _without_comments_reordered(template))
    home = tmp_path / "new" if command == "init" else workspace
    with pytest.raises(SystemExit) as exit_info:
        cli.main(_apply(home, command, path))
    assert exit_info.value.code == 1
    err = capsys.readouterr().err
    assert "unedited template" in err
    assert (HINT in err) is (command == "init")  # the hint is for starting, not for updating
    assert not (tmp_path / "new").exists()
    assert _engagement_events(workspace) == ["engagement.created"]


def test_any_real_change_to_the_template_is_accepted(tmp_path, capsys):
    path = tmp_path / "acme.toml"
    path.write_text(engagement_template().replace('"192.168.3.0/24"', '"192.168.4.0/24"'))
    cli.main(["init", str(tmp_path / "ws"), "--file", str(path)])
    cli.main(["--home", str(tmp_path / "ws"), "scope", "show"])
    shown = json.loads(capsys.readouterr().out.split("\n", 1)[1])
    assert "192.168.4.0/24" in shown["scope"]["include"]


BAD_FILES = [
    ("missing.toml", None, "cannot read engagement file"),
    ("bad.toml", 'name = "e"\n[scope\n', "is not valid TOML"),
    ("bad.toml", 'name = "e"\n[scope]\ninclude = "10.0.0.1"\n', "is not a valid engagement"),
    ("bad.toml", '[scope]\ninclude = ["10.0.0.0/24"]\n', "is not a valid engagement"),
    # A misspelt key must not be ignored: "exlude" would leave a host in scope.
    ("bad.toml", 'name = "e"\n[scope]\nexlude = ["10.0.0.1"]\n', "Extra inputs are not permitted"),
    ("scope.json", '{"include": ["10.0.0.0/24"]}', "engagement files are TOML now"),
]


@pytest.mark.parametrize(("filename", "content", "message"), BAD_FILES)
def test_bad_engagement_file_creates_no_workspace(tmp_path, capsys, filename, content, message):
    path = tmp_path / filename
    if content is not None:
        path.write_text(content)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["init", str(tmp_path / "ws"), "--file", str(path)])
    assert exit_info.value.code == 1
    err = capsys.readouterr().err
    assert message in err
    assert HINT in err
    assert "Traceback" not in err
    assert not (tmp_path / "ws").exists()


@pytest.mark.parametrize(("filename", "content", "message"), BAD_FILES)
def test_bad_engagement_file_leaves_the_scope_unchanged(workspace, tmp_path, capsys, filename, content, message):
    path = tmp_path / filename
    if content is not None:
        path.write_text(content)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--home", str(workspace), "scope", "update", "--file", str(path)])
    assert exit_info.value.code == 1
    assert message in capsys.readouterr().err
    assert _engagement_events(workspace) == ["engagement.created"]


# -- destroy ---------------------------------------------------------------------------
def test_destroy_without_yes_only_shows_the_plan(workspace, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (workspace / "notes.md").write_text("mine")
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["destroy", "ws"])
    assert exit_info.value.code == 1
    out = capsys.readouterr()
    plan = json.loads(out.out)
    assert plan["delete"] == ["artifacts", "petai.db", "petai.toml"]
    assert plan["keep"] == ["notes.md"]
    assert "nothing deleted" in out.err
    assert (workspace / "petai.db").exists()


def test_destroy_keeps_files_petai_did_not_create(workspace, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (workspace / "notes.md").write_text("mine")
    cli.main(["destroy", "ws", "--yes"])
    assert "kept files PETAI did not create: notes.md" in capsys.readouterr().out
    assert sorted(p.name for p in workspace.iterdir()) == ["notes.md"]


def test_destroy_refuses_folders_that_are_not_workspaces(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "petai.db").write_text("not a workspace without petai.toml")
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["destroy", "home", "--yes"])
    assert exit_info.value.code == 1
    assert "is not a PETAI workspace" in capsys.readouterr().err
    assert (tmp_path / "home" / "petai.db").exists()


def test_destroy_refuses_a_symbolic_link(workspace, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "link").symlink_to(workspace, target_is_directory=True)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["destroy", "link", "--yes"])
    assert exit_info.value.code == 1
    assert "symbolic link" in capsys.readouterr().err
    assert (workspace / "petai.db").exists()


def test_destroy_refuses_from_inside_the_workspace(workspace, monkeypatch, capsys):
    monkeypatch.chdir(workspace)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["destroy", ".", "--yes"])
    assert exit_info.value.code == 1
    assert "cd out of it first" in capsys.readouterr().err
    assert (workspace / "petai.db").exists()


def test_destroy_refuses_while_a_scheduler_runs(workspace, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    with workspace_lock(workspace), pytest.raises(SystemExit) as exit_info:  # what `petai run` holds
        cli.main(["destroy", "ws", "--yes"])
    assert exit_info.value.code == 1
    assert "another scheduler or migration is running" in capsys.readouterr().err
    assert (workspace / "petai.db").exists()


# -- other -----------------------------------------------------------------------------
def test_only_scheduling_reads_the_config(workspace, capsys):
    (workspace / "petai.toml").write_text("this is = = broken\n")
    cli.main(["--home", str(workspace), "scope", "show"])
    assert json.loads(capsys.readouterr().out)["name"] == "e"
    with pytest.raises(tomllib.TOMLDecodeError):
        cli.main(["--home", str(workspace), "run", "--fake"])


def test_updating_an_unknown_engagement_writes_nothing(workspace):
    with open_workspace(workspace) as ws:
        engagements = EngagementService(ws.db)
        with pytest.raises(KeyError):
            engagements.update_scope("ENG-9999", engagements.scope("ENG-0001"))
        assert ws.db.all("SELECT * FROM events WHERE kind='engagement.scope_updated'") == []
