import asyncio
from dataclasses import replace

import pytest
from conftest import make_case, scope

from petai.bootstrap import build_scheduler
from petai.models import ExecJob, ReasonJob, TaskSpec, TaskState
from petai.providers.fake import FakeProvider
from petai.run_lock import SchedulerLocked, workspace_lock
from petai.tasks import TaskRegistry
from petai.workspace import initialize_workspace, open_workspace


def test_recovery_failure_releases_lock_without_activating_providers(tmp_path, monkeypatch):
    case, _ = make_case(tmp_path)
    calls = []
    scheduler = build_scheduler(case.workspace, factories={"fake": lambda: calls.append("activated")})

    def fail():
        message = "recovery failed"
        raise RuntimeError(message)

    monkeypatch.setattr(scheduler.recovery, "recover", fail)
    with pytest.raises(RuntimeError, match="recovery failed"):
        asyncio.run(scheduler.run())
    assert calls == []
    with workspace_lock(scheduler.workspace_path):
        assert case.db.one("SELECT 1")[0] == 1


def test_partial_activation_failure_closes_adapters_before_unlock(tmp_path, monkeypatch):
    case, _ = make_case(tmp_path)
    order = []

    class Adapter(FakeProvider):
        async def aclose(self):
            order.append("closed")
            with pytest.raises(SchedulerLocked), workspace_lock(case.home):
                pytest.fail("cleanup ran outside lock")
            assert case.db.one("SELECT 1")[0] == 1

    def first():
        order.append("activated")
        return Adapter()

    def broken():
        message = "activation failed"
        raise RuntimeError(message)

    scheduler = build_scheduler(case.workspace, factories={"fake": first, "broken": broken})
    monkeypatch.setattr(scheduler.recovery, "recover", lambda: order.append("recovered"))
    with pytest.raises(RuntimeError, match="activation failed"):
        asyncio.run(scheduler.run())
    assert order == ["recovered", "activated", "closed"]
    with workspace_lock(scheduler.workspace_path):
        pass


@pytest.mark.parametrize("kind", ["reasoning", "process"])
def test_grants_are_unique_owned_and_released_exactly_once(tmp_path, kind):
    case, _ = make_case(tmp_path, processes_per_target=2, processes_per_service=2)
    governor = case.governor
    other = build_scheduler(case.workspace, providers={}).governor
    acquire = governor.acquire_reasoning if kind == "reasoning" else governor.acquire_process
    first = acquire("TGT-1", "fake")
    second = acquire("TGT-1", "fake")
    assert first != second
    with pytest.raises(ValueError, match="foreign"):
        other.release(first)
    with pytest.raises(ValueError, match="foreign"):
        governor.release(replace(first))
    governor.release(first)
    with pytest.raises(ValueError, match="already released"):
        governor.release(first)
    assert getattr(governor, "reasoning" if kind == "reasoning" else "processes") == 1
    governor.release(second)
    assert governor.reasoning == governor.processes == 0


@pytest.mark.parametrize("kind", ["reason", "exec"])
@pytest.mark.parametrize("failure", ["transition", "create_task"])
def test_dispatch_failure_rolls_back_and_releases_grant(tmp_path, monkeypatch, kind, failure):
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    tid = case.tasks.create(eid, TaskSpec(type="test.noop", objective="test"))
    job = ReasonJob(instruction="test") if kind == "reason" else ExecJob(argv=["true"], purpose="test")
    case.tasks.transition(tid, TaskState.READY, pending_job=job.model_dump())
    scheduler = case.scheduler()
    plan = scheduler.select()
    original = scheduler.tasks.transition

    def fail(*args, **kw):
        if failure == "transition":
            original(*args, **kw)
        message = "dispatch failed"
        raise RuntimeError(message)

    async def scenario():
        if failure == "transition":
            monkeypatch.setattr(scheduler.tasks, "transition", fail)
        else:
            monkeypatch.setattr(asyncio, "create_task", fail)
        with pytest.raises(RuntimeError, match="dispatch failed"):
            scheduler.dispatch(plan)
        assert not scheduler.running
        assert scheduler.governor.reasoning == scheduler.governor.processes == 0
        assert case.tasks.get(tid)["state"] == "ready"

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["claimed", "cancelled", "updated"])
def test_dispatch_rejects_stale_selection_without_leaking_grant(tmp_path, change):
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    tid = case.tasks.create(eid, TaskSpec(type="test.noop", objective="test"))
    job = ReasonJob(instruction="test")
    case.tasks.transition(tid, TaskState.READY, pending_job=job.model_dump())
    scheduler = case.scheduler()
    plan = scheduler.select()

    with open_workspace(case.home) as other:
        tasks = TaskRegistry(other.db)
        if change == "claimed":
            assert tasks.claim_ready(
                tid,
                expected_updated_at=plan.task["updated_at"],
                reason="other owner",
                lease_owner="other",
                lease_expires_at=100,
            )
        elif change == "cancelled":
            tasks.request_cancel(tid)
        else:
            other.db.execute(
                "UPDATE tasks SET priority=?, updated_at=? WHERE id=?",
                (1, plan.task["updated_at"] + 1, tid),
            )

    async def scenario():
        assert not scheduler.dispatch(plan)
        assert not scheduler.running
        assert scheduler.governor.reasoning == scheduler.governor.processes == 0

    asyncio.run(scenario())
    task = case.tasks.get(tid)
    if change == "claimed":
        assert task["state"] == "running"
        assert task["lease_owner"] == "other"
        events = case.db.all(
            "SELECT seq FROM events WHERE task_id=? AND kind='task.state' AND json_extract(data,'$.to')='running'",
            (tid,),
        )
        assert len(events) == 1
    else:
        assert task["state"] == "ready"


def test_expired_selection_is_rejected_and_promoted_to_failed(tmp_path):
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    tid = case.tasks.create(eid, TaskSpec(type="test.noop", objective="test"))
    job = ReasonJob(instruction="test")
    case.tasks.transition(tid, TaskState.READY, pending_job=job.model_dump(), deadline_at=0)
    scheduler = case.scheduler()
    plan = scheduler.select()

    async def scenario():
        assert not scheduler.dispatch(plan)
        assert not scheduler.running
        assert scheduler.governor.reasoning == 0
        scheduler.promote()

    asyncio.run(scenario())
    assert case.tasks.get(tid)["state"] == "failed"


def test_scheduler_and_migration_share_kernel_lock(tmp_path):
    case, _ = make_case(tmp_path)
    with workspace_lock(case.home):
        with pytest.raises(SchedulerLocked):
            initialize_workspace(case.home)
        with pytest.raises(SchedulerLocked):
            asyncio.run(case.scheduler().run())
    initialize_workspace(case.home)


@pytest.mark.parametrize("stop", ["cancel", "failure"])
def test_run_drains_jobs_releases_slots_and_closes_adapters(tmp_path, monkeypatch, stop):
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    tid = case.tasks.create(eid, TaskSpec(type="test.think", objective="test"))
    order = []

    async def scenario():
        started = asyncio.Event()

        class Adapter(FakeProvider):
            async def invoke(self, _request):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    order.append("drained")

            async def aclose(self):
                assert scheduler.governor.reasoning == 0
                assert not scheduler.running
                order.append("closed")

        scheduler = build_scheduler(case.workspace, factories={"fake": Adapter})
        if stop == "failure":
            original = scheduler.heartbeat

            def heartbeat():
                original()
                if started.is_set():
                    message = "loop failed"
                    raise RuntimeError(message)

            monkeypatch.setattr(scheduler, "heartbeat", heartbeat)
        scheduler.cfg.tick_s = 0.001
        task = asyncio.create_task(scheduler.run())
        await asyncio.wait_for(started.wait(), 1)
        if stop == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(RuntimeError, match="loop failed"):
                await task
        assert case.tasks.get(tid)["state"] == "cancelled"
        assert order == ["drained", "closed"]
        with workspace_lock(scheduler.workspace_path):
            pass
        with pytest.raises(RuntimeError, match="single-use"):
            await scheduler.run()

    asyncio.run(scenario())


def test_immediate_stop_cancels_workers_before_their_first_step(tmp_path):
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    tid = case.tasks.create(eid, TaskSpec(type="test.noop", objective="test"))
    scheduler = case.scheduler()
    asyncio.run(scheduler.run(max_seconds=0))
    assert case.tasks.get(tid)["state"] == "cancelled"
    assert not scheduler.running


def test_borrowed_provider_cleanup_stays_with_caller(tmp_path):
    case, _ = make_case(tmp_path)
    closed = []

    class Adapter(FakeProvider):
        async def aclose(self):
            closed.append(True)

    provider = Adapter()
    scheduler = build_scheduler(case.workspace, providers={"fake": provider})
    asyncio.run(scheduler.run())
    assert not closed
    asyncio.run(provider.aclose())
    assert closed == [True]


def test_adapter_cleanup_failure_still_closes_remaining_adapters_and_unlocks(tmp_path):
    case, _ = make_case(tmp_path)
    closed = []

    class Adapter(FakeProvider):
        async def aclose(self):
            closed.append("first")

    class Broken(Adapter):
        async def aclose(self):
            closed.append("broken")
            message = "close failed"
            raise RuntimeError(message)

    scheduler = build_scheduler(case.workspace, factories={"fake": Adapter, "other": Broken})
    with pytest.raises(RuntimeError, match="close failed"):
        asyncio.run(scheduler.run())
    assert closed == ["broken", "first"]
    with workspace_lock(scheduler.workspace_path):
        pass
