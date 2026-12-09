import asyncio
import os
import sys
import time

import pytest
from conftest import make_case, scope

from petai.authorization import AuthorizationDenied, ExecutionAuthorization
from petai.executor import Executor, pid_alive
from petai.models import ExecJob, TaskSpec, TaskState
from petai.recovery import RecoveryService


def prepare_execution(case, job=None):
    job = job or ExecJob(argv=["echo", "10.0.0.7"], purpose="test")
    eid = case.create_engagement("test", scope())
    tid = case.tasks.create(eid, TaskSpec(type="test.noop", objective="test"))
    case.tasks.transition(tid, TaskState.READY, pending_job=job.model_dump())
    case.tasks.transition(tid, TaskState.RUNNING)
    authorization = ExecutionAuthorization(case.db, case.tasks, case.engagements)
    return eid, tid, job, authorization, Executor(case.db, case.artifacts, authorization)


@pytest.mark.parametrize("change", ["scope", "cancel", "deadline", "action", "budget"])
def test_executor_revalidates_current_authority_before_spawning(tmp_path, monkeypatch, change):
    case, _ = make_case(tmp_path)
    eid, tid, job, authorization, executor = prepare_execution(case)
    request = authorization.authorize(tid, job)
    if change == "scope":
        case.engagements.update_scope(eid, scope(exclude=["10.0.0.7"]))
    elif change == "cancel":
        case.tasks.request_cancel(tid)
    elif change == "deadline":
        case.tasks.update(tid, deadline_at=time.time() - 1)
    elif change == "action":
        case.tasks.update(tid, pending_job=ExecJob(argv=["echo", "different"], purpose="test").model_dump())
    else:
        usage = case.tasks.get(tid)["usage"]
        usage["executions"] = 100
        case.tasks.update(tid, usage=usage)

    async def forbidden(*_args, **_kw):
        pytest.fail("stale authorization reached subprocess creation")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    with pytest.raises(AuthorizationDenied):
        asyncio.run(executor.run(request))
    assert case.db.one("SELECT COUNT(*) n FROM executions")["n"] == 0


def test_spawn_failure_records_failure_and_releases_process_resources(tmp_path, monkeypatch):
    case, _ = make_case(tmp_path)
    _, tid, job, authorization, executor = prepare_execution(case)

    async def fail(*_args, **_kw):
        message = "spawn failed"
        raise OSError(message)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail)
    with pytest.raises(OSError, match="spawn failed"):
        asyncio.run(executor.run(authorization.authorize(tid, job)))
    assert not executor._processes
    assert case.db.one("SELECT status FROM executions")["status"] == "failed"


def test_recording_failure_after_spawn_kills_and_reaps_child(tmp_path, monkeypatch):
    case, _ = make_case(tmp_path)
    job = ExecJob(argv=[sys.executable, "-c", "import time; time.sleep(30)"], purpose="wait")
    _, tid, job, authorization, executor = prepare_execution(case, job)
    started = []
    original = case.db.event

    def fail(kind, data=None, **kw):
        if kind == "exec.started":
            started.append(data["pid"])
            message = "journal failed"
            raise OSError(message)
        return original(kind, data, **kw)

    monkeypatch.setattr(case.db, "event", fail)
    with pytest.raises(OSError, match="journal failed"):
        asyncio.run(executor.run(authorization.authorize(tid, job)))
    assert len(started) == 1 and not pid_alive(started[0])
    assert not executor._processes


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
def test_execution_stop_reaps_child_and_preserves_partial_output(tmp_path, stop):
    case, _ = make_case(tmp_path)
    ready = tmp_path / "ready.txt"
    script = "import sys,time; print('partial output', flush=True); open(sys.argv[1], 'w').close(); time.sleep(30)"
    job = ExecJob(
        argv=[sys.executable, "-c", script, str(ready)],
        purpose="test cleanup",
        timeout_s=0.3 if stop == "timeout" else 10,
    )
    _, tid, job, authorization, executor = prepare_execution(case, job)

    async def scenario():
        worker = asyncio.create_task(executor.run(authorization.authorize(tid, job)))
        async with asyncio.timeout(2):
            while not ready.exists():
                await asyncio.sleep(0.005)
        if stop == "cancel":
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
        else:
            assert (await worker).status == "killed"
        assert not executor._processes

    asyncio.run(scenario())
    row = case.db.one("SELECT * FROM executions")
    assert row["status"] == "killed" and not pid_alive(row["pid"])
    assert case.artifacts.read_text(row["stdout_artifact"]) == "partial output\n"


def test_recovery_never_signals_an_unverified_live_pid(tmp_path, monkeypatch):
    case, _ = make_case(tmp_path)
    eid, tid, _, _, _ = prepare_execution(case, ExecJob(argv=["true"], purpose="test", idempotent=True))
    case.db.execute(
        "INSERT INTO executions(id, task_id, engagement_id, argv, purpose, status, pid, created_at)"
        " VALUES ('EXEC-old', ?, ?, '[]', 'test', 'running', ?, 0)",
        (tid, eid, os.getpid()),
    )

    def forbidden(*_args):
        pytest.fail("recovery attempted to signal an unverified process group")

    monkeypatch.setattr(os, "killpg", forbidden)
    RecoveryService(case.db, case.tasks).recover()
    assert case.tasks.get(tid)["state"] == "dead_letter"
    assert case.db.one("SELECT status FROM executions")["status"] == "orphaned"
