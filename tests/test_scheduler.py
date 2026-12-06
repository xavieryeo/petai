import json
import time

import pytest
from conftest import make_case, run, scope

from petai.models import Budget, ProviderError, TaskSpec, TaskState
from petai.run_lock import SchedulerLocked, workspace_lock


def _states(rt):
    return {t["id"]: t["state"] for t in rt.tasks.list()}


def test_dag_dependencies_and_blocking(tmp_path):
    rt, _ = make_case(tmp_path)
    eid = rt.create_engagement("e", scope())
    a = rt.tasks.create(eid, TaskSpec(type="test.noop", objective="a"))
    b = rt.tasks.create(eid, TaskSpec(type="test.noop", objective="b", dependencies=[a]))
    f = rt.tasks.create(eid, TaskSpec(type="test.fail", objective="f"))
    c = rt.tasks.create(eid, TaskSpec(type="test.noop", objective="c", dependencies=[b, f]))
    run(rt)
    s = _states(rt)
    assert s[a] == s[b] == "completed"
    assert s[f] == "failed"
    assert s[c] == "blocked"
    # b only became ready after a completed
    ev = [
        (e["task_id"], json.loads(e["data"]))
        for e in rt.db.all("SELECT task_id, data FROM events WHERE kind='task.state' ORDER BY seq")
    ]
    a_done = next(i for i, (t, d) in enumerate(ev) if t == a and d["to"] == "completed")
    b_ready = next(i for i, (t, d) in enumerate(ev) if t == b and d["to"] == "ready")
    assert b_ready > a_done


def test_fairness_across_targets_and_slot_limits(tmp_path):
    rt, fake = make_case(
        tmp_path, responder=lambda r: "ok", delay=0.05, slots=3, global_reasoning=3, reasoning_per_target=2
    )
    eid = rt.create_engagement("e", scope())
    targets = {name: rt.add_target(eid, ip) for name, ip in [("A", "10.0.0.1"), ("B", "10.0.0.2"), ("C", "10.0.0.3")]}
    for name, n in [("A", 13), ("B", 5), ("C", 3)]:
        for i in range(n):
            rt.tasks.create(eid, TaskSpec(type="test.think", objective=f"{name}{i}", target_id=targets[name]))
    run(rt)
    assert all(s == "completed" for s in _states(rt).values())
    assert fake.max_active <= 3
    first_reasoning = [
        json.loads(r["data"])["target_group"]
        for r in rt.db.all(
            "SELECT data FROM events WHERE kind='scheduler.decision' AND json_extract(data,'$.job')='reason'"
            " ORDER BY seq LIMIT 3"
        )
    ]
    # Target A's 13 tasks must not monopolise the first three reasoning slots.
    assert sorted(first_reasoning) == sorted(targets.values())


def test_provider_slot_limit(tmp_path):
    rt, fake = make_case(
        tmp_path, responder=lambda r: "ok", delay=0.05, slots=2, global_reasoning=5, reasoning_per_target=5
    )
    eid = rt.create_engagement("e", scope())
    for i in range(6):
        rt.tasks.create(eid, TaskSpec(type="test.think", objective=str(i)))
    run(rt)
    assert fake.max_active == 2


def test_priority_and_aging(tmp_path):
    rt, _ = make_case(tmp_path)
    eid = rt.create_engagement("e", scope())
    low = rt.tasks.create(eid, TaskSpec(type="test.noop", objective="low", priority=10))
    high = rt.tasks.create(eid, TaskSpec(type="test.noop", objective="high", priority=50))
    sched = rt.scheduler()
    sched.promote()
    assert sched.select().task["id"] == high
    # Age the low-priority task by 10 minutes: 10 + 5*10 = 60 > 50
    rt.db.execute("UPDATE tasks SET ready_since=? WHERE id=?", (time.time() - 600, low))
    assert sched.select().task["id"] == low


def test_idempotency_key(tmp_path):
    rt, _ = make_case(tmp_path)
    eid = rt.create_engagement("e", scope())
    a = rt.tasks.create(eid, TaskSpec(type="test.noop", objective="x", idempotency_key="k"))
    b = rt.tasks.create(eid, TaskSpec(type="test.noop", objective="x", idempotency_key="k"))
    assert a == b


def test_malformed_response_bounded_correction(tmp_path):
    calls = []

    def responder(req):
        calls.append(req)
        return "not json" if len(calls) == 1 else {"verdict": "validated", "rationale": "fine"}

    rt, _ = make_case(tmp_path, responder=responder)
    eid = rt.create_engagement("e", scope())
    art = rt.artifacts.put("line1\nline2\n", type="command_output", engagement_id=eid)
    obs = rt.knowledge.add_observation(
        engagement_id=eid, statement="s", evidence=[{"artifact_id": art, "lines": [1, 2]}]
    )
    t = rt.tasks.create(eid, TaskSpec(type="review.finding", objective="r", params={"observation_id": obs}))
    run(rt)
    assert rt.tasks.get(t)["state"] == "completed"
    assert "previous_response_invalid" in calls[1].prompt
    assert rt.knowledge.get(obs)["status"] == "validated"


@pytest.mark.parametrize(
    ("kind", "retry_after_s", "retries"),
    [("quota_exhausted", 3600, 0), ("auth", None, 0), ("rate_limited", 45, 1)],
)
def test_provider_errors_pause_with_appropriate_retry_charge(tmp_path, kind, retry_after_s, retries):
    rt, _ = make_case(tmp_path, responder=lambda r: ProviderError(kind, "provider error", retry_after_s))
    eid = rt.create_engagement("e", scope())
    t = rt.tasks.create(eid, TaskSpec(type="test.think", objective="x"))
    run(rt, max_provider_wait_s=0)
    task = rt.tasks.get(t)
    assert task["state"] == "ready"
    assert task["usage"]["retries"] == retries
    assert rt.provider_state.provider_paused("fake")[0]


def test_transient_errors_retry_then_fail(tmp_path):
    rt, fake = make_case(tmp_path, responder=lambda r: ProviderError("unavailable", "service error"))
    eid = rt.create_engagement("e", scope())
    t = rt.tasks.create(eid, TaskSpec(type="test.think", objective="x", budget=Budget(max_retries=2)))
    run(rt, max_provider_wait_s=0)
    assert rt.tasks.get(t)["state"] == "failed"
    assert len(fake.calls) == 3
    assert not rt.provider_state.provider_paused("fake")[0]


def test_recovery_after_crash(tmp_path):
    rt, _ = make_case(tmp_path)
    eid = rt.create_engagement("e", scope())
    t = rt.tasks.create(eid, TaskSpec(type="test.noop", objective="x"))
    rt.tasks.transition(t, TaskState.READY)
    rt.tasks.transition(t, TaskState.RUNNING, lease_owner="dead", lease_expires_at=0)
    run(rt)
    assert rt.tasks.get(t)["state"] == "completed"
    assert rt.tasks.get(t)["usage"]["retries"] == 1


def test_orphaned_non_idempotent_exec_goes_to_dead_letter(tmp_path):
    rt, _ = make_case(tmp_path)
    eid = rt.create_engagement("e", scope())
    t = rt.tasks.create(eid, TaskSpec(type="test.noop", objective="x"))
    rt.tasks.transition(t, TaskState.READY)
    rt.tasks.transition(
        t, TaskState.RUNNING, pending_job={"kind": "exec", "argv": ["true"], "purpose": "p", "idempotent": False}
    )
    rt.db.execute(
        "INSERT INTO executions(id, task_id, engagement_id, argv, purpose, status, pid, created_at)"
        " VALUES ('EXEC-9', ?, ?, '[]', 'p', 'running', 999999, 0)",
        (t, eid),
    )
    run(rt)
    assert rt.tasks.get(t)["state"] == "dead_letter"


def test_cancel_cascades(tmp_path):
    rt, _ = make_case(tmp_path)
    eid = rt.create_engagement("e", scope())
    p = rt.tasks.create(eid, TaskSpec(type="test.noop", objective="p"))
    c = rt.tasks.create(eid, TaskSpec(type="test.noop", objective="c"), parent_id=p)
    rt.tasks.request_cancel(p)
    run(rt)
    assert rt.tasks.get(p)["state"] == rt.tasks.get(c)["state"] == "cancelled"
    assert rt.tasks.get(c)["ancestor_ids"] == [p]


def test_scheduler_lock(tmp_path):
    rt, _ = make_case(tmp_path)
    with (
        workspace_lock(rt.home / "scheduler.lock"),
        pytest.raises(SchedulerLocked),
        workspace_lock(rt.home / "scheduler.lock"),
    ):
        pytest.fail("lock unexpectedly acquired")


def test_active_targets_admission(tmp_path):
    rt, _ = make_case(
        tmp_path, responder=lambda r: "ok", delay=0.05, active_targets=2, global_reasoning=4, reasoning_per_target=1
    )
    eid = rt.create_engagement("e", scope())
    tgts = [rt.add_target(eid, f"10.0.0.{i}") for i in range(1, 5)]  # created oldest-first
    tasks = {g: rt.tasks.create(eid, TaskSpec(type="test.think", objective=g, target_id=g)) for g in tgts}
    run(rt)
    assert all(t["state"] == "completed" for t in rt.tasks.list())  # nobody starves

    def first_decision_seq(tgt):
        r = rt.db.one(
            "SELECT MIN(seq) s FROM events WHERE kind='scheduler.decision' AND json_extract(data,'$.target_group')=?",
            (tgt,),
        )
        return r["s"]

    def completed_seq(task_id):
        r = rt.db.one(
            "SELECT seq FROM events WHERE task_id=? AND kind='task.state' AND json_extract(data,'$.to')='completed'",
            (task_id,),
        )
        return r["seq"]

    # The two oldest targets form the working set; the 3rd/4th open only after one drains.
    first_finish = min(completed_seq(tasks[tgts[0]]), completed_seq(tasks[tgts[1]]))
    assert first_decision_seq(tgts[2]) > first_finish
    assert first_decision_seq(tgts[3]) > first_finish
    # and the newest target was explicitly held back early on
    assert any(
        tgts[3] in json.loads(r["data"])["held_targets"]
        for r in rt.db.all("SELECT data FROM events WHERE kind='scheduler.decision'")
    )
