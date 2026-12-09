"""`petai engagement delete`: archive by default, purge with --purge, restore."""

import json

import pytest
from conftest import make_case, run, scope

from petai import cli
from petai.engagements import EngagementArchived, EngagementStateError
from petai.models import TaskSpec, TaskState
from petai.run_lock import workspace_lock

# Every table whose rows belong to one engagement, and the column naming it.
OWNED = {
    "targets": "engagement_id",
    "tasks": "engagement_id",
    "executions": "engagement_id",
    "invocations": "engagement_id",
    "observations": "engagement_id",
    "nodes": "engagement_id",
}


def petai(home, *argv):
    cli.main(["--home", str(home), *argv])


def rows(rt, table, eid):
    return rt.db.one(f"SELECT count(*) FROM {table} WHERE {OWNED[table]}=?", (eid,))[0]  # noqa: S608


def kinds(rt, eid):
    return [r["kind"] for r in rt.db.all("SELECT kind FROM events WHERE engagement_id=? ORDER BY seq", (eid,))]


@pytest.fixture
def case(tmp_path):
    """Two engagements with finished work: tasks, invocations, artifacts, an observation."""
    rt, _ = make_case(tmp_path)
    eids = []
    for name in ("doomed", "kept"):
        eid = rt.create_engagement(name, scope())
        tid = rt.add_target(eid, "10.0.0.5")
        parent = rt.tasks.create(eid, TaskSpec(type="test.think", objective="think", target_id=tid))
        rt.tasks.create(eid, TaskSpec(type="test.noop", objective="child"), parent_id=parent)
        art = rt.artifacts.put("shared bytes", type="note", engagement_id=eid)
        rt.knowledge.add_observation(
            engagement_id=eid, statement="seen", target_id=tid, evidence=[{"artifact_id": art, "lines": [1, 1]}]
        )
        rt.artifacts.put(f"only {name}", type="note", engagement_id=eid)
        eids.append(eid)
    run(rt)
    for t in rt.tasks.list():
        assert t["state"] == TaskState.COMPLETED, t
    return rt, *eids


def test_delete_needs_an_explicit_engagement(case, capsys):
    rt, doomed, _ = case
    with pytest.raises(SystemExit) as exit_info:
        petai(rt.home, "engagement", "delete", "--yes")
    assert exit_info.value.code == 2
    assert "requires -e ENGAGEMENT" in capsys.readouterr().err
    assert rt.engagements.get(doomed)["archived_at"] is None


@pytest.mark.parametrize("purge", [False, True])
def test_without_yes_it_only_shows_what_would_change(case, capsys, purge):
    rt, doomed, _ = case
    with pytest.raises(SystemExit) as exit_info:
        petai(rt.home, "-e", doomed, "engagement", "delete", *(["--purge"] if purge else []))
    assert exit_info.value.code == 1
    out, err = capsys.readouterr()
    preview = json.loads(out)
    assert preview["action"] == ("purge" if purge else "archive")
    assert preview["contents"]["tasks"] == 2
    assert f"add --yes to {preview['action']} {doomed}" in err
    assert rt.engagements.get(doomed)["archived_at"] is None
    assert kinds(rt, doomed)[-1] != "engagement.archived"


def test_archive_hides_the_engagement_and_refuses_changes_until_restored(case, tmp_path, capsys):
    rt, doomed, kept = case
    petai(rt.home, "-e", doomed, "engagement", "delete", "--yes")
    assert json.loads(capsys.readouterr().out)["archived_at"] is not None

    petai(rt.home, "engagement", "list")
    assert [e["id"] for e in json.loads(capsys.readouterr().out)] == [kept]
    petai(rt.home, "engagement", "list", "--archived")
    assert [e["id"] for e in json.loads(capsys.readouterr().out)] == [doomed, kept]
    assert rt.engagements.latest_id() == kept

    # Data is kept and readable.
    petai(rt.home, "-e", doomed, "engagement", "show")
    assert json.loads(capsys.readouterr().out)["name"] == "doomed"
    assert rows(rt, "tasks", doomed) == 2

    # No new work or scope changes, from people or from agents' child tasks.
    with pytest.raises(EngagementArchived):
        rt.tasks.create(doomed, TaskSpec(type="test.noop", objective="more"))
    with pytest.raises(EngagementArchived):
        rt.add_target(doomed, "10.0.0.6")
    path = tmp_path / "e.toml"
    path.write_text('name = "renamed"\n[scope]\ninclude = ["10.0.0.0/24"]\n')
    with pytest.raises(SystemExit) as exit_info:
        petai(rt.home, "-e", doomed, "engagement", "update", "--file", str(path))
    assert exit_info.value.code == 1
    assert "is archived; restore it first" in capsys.readouterr().err

    petai(rt.home, "-e", doomed, "engagement", "restore")
    assert json.loads(capsys.readouterr().out)["archived_at"] is None
    rt.tasks.create(doomed, TaskSpec(type="test.noop", objective="more"))
    assert kinds(rt, doomed)[-3:-1] == ["engagement.archived", "engagement.restored"]


def test_archiving_twice_and_restoring_an_active_engagement_are_refused(case):
    rt, doomed, _ = case
    rt.engagements.archive(doomed)
    with pytest.raises(EngagementStateError, match="already archived; add --purge"):
        rt.engagements.archive(doomed)
    rt.engagements.restore(doomed)
    with pytest.raises(EngagementStateError, match="not archived"):
        rt.engagements.restore(doomed)


@pytest.mark.parametrize("purge", [False, True])
def test_unfinished_work_blocks_delete(case, capsys, purge):
    rt, doomed, _ = case
    rt.tasks.create(doomed, TaskSpec(type="test.noop", objective="still to do"))
    before = {table: rows(rt, table, doomed) for table in OWNED}
    with pytest.raises(SystemExit) as exit_info:
        petai(rt.home, "-e", doomed, "engagement", "delete", "--yes", *(["--purge"] if purge else []))
    assert exit_info.value.code == 1
    assert "1 unfinished task(s)" in capsys.readouterr().err
    assert {table: rows(rt, table, doomed) for table in OWNED} == before
    assert rt.engagements.get(doomed)["archived_at"] is None


def test_delete_waits_for_no_scheduler(case, capsys):
    rt, doomed, _ = case
    with workspace_lock(rt.home), pytest.raises(SystemExit) as exit_info:
        petai(rt.home, "-e", doomed, "engagement", "delete", "--yes", "--purge")
    assert exit_info.value.code == 1
    assert "another scheduler" in capsys.readouterr().err
    assert rt.engagements.exists(doomed)


def test_purge_removes_the_engagement_and_its_data_and_keeps_the_journal(case, capsys):
    rt, doomed, kept = case
    rt.engagements.archive(doomed)  # an archived engagement can still be purged
    kept_before = {table: rows(rt, table, kept) for table in OWNED}
    blobs = rt.home / "artifacts" / "sha256"
    files_before = {p.name for p in blobs.rglob("*") if p.is_file()}
    journal_before = kinds(rt, doomed)

    petai(rt.home, "-e", doomed, "engagement", "delete", "--purge", "--yes")
    removed = json.loads(capsys.readouterr().out)["removed"]
    assert removed["tasks"] == 2
    assert removed["observations"] == 1
    assert removed["blobs"] >= 1

    assert not rt.engagements.exists(doomed)
    assert {table: rows(rt, table, doomed) for table in OWNED} == dict.fromkeys(OWNED, 0)
    assert rt.db.all("SELECT * FROM evidence WHERE observation_id NOT IN (SELECT id FROM observations)") == []
    assert rt.db.all("SELECT * FROM edges WHERE source_id NOT IN (SELECT id FROM nodes)") == []
    assert {table: rows(rt, table, kept) for table in OWNED} == kept_before

    # The journal keeps history and records the purge.
    assert kinds(rt, doomed) == [*journal_before, "engagement.purged"]
    purged = json.loads(rt.db.one("SELECT data FROM events WHERE kind='engagement.purged'")["data"])
    assert purged["name"] == "doomed"
    assert purged["scope"]["include"] == scope().include

    # Blobs only the purged engagement used are gone; shared ones stay readable.
    files_after = {p.name for p in blobs.rglob("*") if p.is_file()}
    assert files_after < files_before
    assert rt.db.one("SELECT count(*) FROM blobs")[0] == len(files_after)
    for art in rt.db.all("SELECT id FROM nodes WHERE type='artifact'"):
        rt.artifacts.read_bytes(art["id"])

    assert rt.db.all("PRAGMA foreign_key_check") == []
    assert rt.db.one("PRAGMA integrity_check")[0] == "ok"
    petai(rt.home, "engagement", "list", "--archived")
    assert [e["id"] for e in json.loads(capsys.readouterr().out)] == [kept]
