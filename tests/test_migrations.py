import json

from conftest import WorkspaceCase, make_case, run, scope

from petai.db import SCHEMA_VERSION
from petai.models import ReasonJob, TaskSpec, TaskState
from petai.workspace import initialize_workspace


def test_v1_workspace_preserves_history_and_resumes_reasoning(tmp_path):
    rt, fake = make_case(tmp_path)
    eid = rt.create_engagement("existing", scope())
    completed = rt.tasks.create(eid, TaskSpec(type="test.think", objective="Prior work"))
    run(rt)
    historical_invocation = dict(rt.db.one("SELECT * FROM invocations WHERE task_id=?", (completed,)))
    historical_events = rt.explain(completed)
    pending = rt.tasks.create(eid, TaskSpec(type="test.think", objective="Pending work"))
    rt.tasks.transition(
        pending, TaskState.READY, pending_job=ReasonJob(instruction="Continue").model_dump() | {"tier": "advanced"}
    )
    # Restore the required columns and stored routing metadata from schema v1,
    # which predates Alembic.
    rt.db.execute("DROP TABLE alembic_version")
    rt.db.execute("ALTER TABLE tasks ADD COLUMN model_profile TEXT NOT NULL DEFAULT '{}'")
    rt.db.execute("ALTER TABLE invocations ADD COLUMN tier TEXT NOT NULL DEFAULT 'standard'")
    rt.db.execute("ALTER TABLE provider_state ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0")
    rt.db.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    rt.db.execute(
        "UPDATE tasks SET model_profile=?, checkpoint=? WHERE id=?",
        (
            json.dumps({"tier": "advanced", "provider": "retired-provider"}),
            json.dumps({"affinity_provider": "retired-provider", "progress": "preserved"}),
            pending,
        ),
    )
    home, config = rt.home, rt.config
    rt.close()

    initialize_workspace(home)
    rt = WorkspaceCase(home, config, {"fake": fake})
    assert rt.db.one("SELECT value FROM meta WHERE key='schema_version'")["value"] == str(SCHEMA_VERSION)
    assert "model_profile" not in {r["name"] for r in rt.db.all("PRAGMA table_info(tasks)")}
    assert "tier" not in {r["name"] for r in rt.db.all("PRAGMA table_info(invocations)")}
    assert rt.explain(completed) == historical_events
    assert dict(rt.db.one("SELECT * FROM invocations WHERE task_id=?", (completed,))) == historical_invocation
    assert rt.tasks.get(pending)["checkpoint"] == {"progress": "preserved"}
    assert "tier" not in rt.tasks.get(pending)["pending_job"]
    # Reopening must be idempotent, and new invocations must fit the migrated schema.
    rt.db.migrate()
    run(rt)
    assert rt.tasks.get(pending)["state"] == "completed"
    assert rt.db.one("SELECT COUNT(*) n FROM invocations")["n"] == 2
    assert rt.db.one("PRAGMA integrity_check")[0] == "ok"
    rt.close()


def test_v2_workspace_clears_circuit_pause_and_preserves_other_pauses(tmp_path):
    rt, fake = make_case(tmp_path)
    # Schema v2 predates Alembic.
    rt.db.execute("DROP TABLE alembic_version")
    rt.db.execute("ALTER TABLE provider_state ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0")
    rt.db.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
    rt.provider_state.pause_provider("fake", 120, "circuit open after 3 consecutive failures")
    reasons = {
        "limited": "throttled",
        "quota": "usage allowance exhausted",
        "auth": "authentication required (petai provider resume)",
    }
    for provider, reason in reasons.items():
        rt.provider_state.pause_provider(provider, 3600, reason)
    pauses = {
        provider: dict(
            rt.db.one("SELECT provider, paused_until, pause_reason FROM provider_state WHERE provider=?", (provider,))
        )
        for provider in reasons
    }
    history = [dict(row) for row in rt.db.all("SELECT * FROM events ORDER BY seq")]
    home, config = rt.home, rt.config
    rt.close()

    initialize_workspace(home)
    rt = WorkspaceCase(home, config, {"fake": fake})
    assert rt.db.one("SELECT value FROM meta WHERE key='schema_version'")["value"] == str(SCHEMA_VERSION)
    assert "consecutive_failures" not in {row["name"] for row in rt.db.all("PRAGMA table_info(provider_state)")}
    assert rt.governor.can_reason(None, "fake")[0]
    for provider, expected in pauses.items():
        assert dict(rt.db.one("SELECT * FROM provider_state WHERE provider=?", (provider,))) == expected
        assert rt.provider_state.provider_paused(provider) == (True, reasons[provider])
    assert [dict(row) for row in rt.db.all("SELECT * FROM events ORDER BY seq")] == history
    rt.db.migrate()
    rt.provider_state.resume_provider("auth")
    assert not rt.provider_state.provider_paused("auth")[0]
    assert rt.db.one("PRAGMA integrity_check")[0] == "ok"
    rt.close()
