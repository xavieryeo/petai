import json

from conftest import make_rt, run, scope

from petai.db import SCHEMA_VERSION
from petai.models import ReasonJob, TaskSpec, TaskState
from petai.runtime import Runtime


def test_v1_workspace_preserves_history_and_resumes_reasoning(tmp_path):
    rt, fake = make_rt(tmp_path)
    eid = rt.create_engagement("existing", scope())
    completed = rt.tasks.create(eid, TaskSpec(type="test.think", objective="Prior work"))
    run(rt)
    historical_invocation = dict(rt.db.one("SELECT * FROM invocations WHERE task_id=?", (completed,)))
    historical_events = rt.explain(completed)
    pending = rt.tasks.create(eid, TaskSpec(type="test.think", objective="Pending work"))
    rt.tasks.transition(
        pending, TaskState.READY, pending_job=ReasonJob(instruction="Continue").model_dump() | {"tier": "advanced"}
    )
    # Restore the required columns and stored routing metadata from schema v1.
    rt.db.execute("ALTER TABLE tasks ADD COLUMN model_profile TEXT NOT NULL DEFAULT '{}'")
    rt.db.execute("ALTER TABLE invocations ADD COLUMN tier TEXT NOT NULL DEFAULT 'standard'")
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

    rt = Runtime(home, config, {"fake": fake})
    assert rt.db.one("SELECT value FROM meta WHERE key='schema_version'")["value"] == str(SCHEMA_VERSION)
    assert "model_profile" not in {r["name"] for r in rt.db.all("PRAGMA table_info(tasks)")}
    assert "tier" not in {r["name"] for r in rt.db.all("PRAGMA table_info(invocations)")}
    assert rt.explain(completed) == historical_events
    assert dict(rt.db.one("SELECT * FROM invocations WHERE task_id=?", (completed,))) == historical_invocation
    assert rt.tasks.get(pending)["checkpoint"] == {"progress": "preserved"}
    assert "tier" not in rt.tasks.get(pending)["pending_job"]
    # Reopening must be idempotent, and new invocations must fit the migrated schema.
    rt.db.init_schema()
    run(rt)
    assert rt.tasks.get(pending)["state"] == "completed"
    assert rt.db.one("SELECT COUNT(*) n FROM invocations")["n"] == 2
    assert rt.db.one("PRAGMA integrity_check")[0] == "ok"
    rt.close()
