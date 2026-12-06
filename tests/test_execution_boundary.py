import asyncio
import os
import sys
import time
from pathlib import Path

import pytest
from conftest import make_case, scope

from petai.authorization import AuthorizationDenied, AuthorizedExecution, ExecutionAuthorization
from petai.executor import Executor, pid_alive
from petai.models import ExecJob, TaskSpec, TaskState
from petai.recovery import RecoveryService


def prepare_execution(case, job=None, *, approval=False):
    job = job or ExecJob(argv=["true"], purpose="test")
    eid = case.create_engagement(
        "test",
        scope(
            allowed_tools=["true", "echo", Path(sys.executable).name], approval_required=["true"] if approval else []
        ),
    )
    tid = case.tasks.create(eid, TaskSpec(type="test.noop", objective="test"))
    case.tasks.transition(tid, TaskState.READY, pending_job=job.model_dump())
    case.tasks.transition(tid, TaskState.RUNNING)
    authorization = ExecutionAuthorization(case.db, case.tasks, case.engagements, case.approvals)
    return eid, tid, job, authorization, Executor(case.db, case.artifacts, authorization)


@pytest.mark.parametrize("change", ["scope", "window", "cancel", "deadline", "action", "budget"])
def test_executor_revalidates_current_authority_before_spawning(tmp_path, monkeypatch, change):
    case, _ = make_case(tmp_path)
    eid, tid, job, authorization, executor = prepare_execution(case)
    request = authorization.authorize(tid, job)
    if change == "scope":
        case.engagements.update_scope(eid, scope(allowed_tools=[]))
    elif change == "window":
        case.engagements.update_scope(eid, scope(not_after=time.time() - 1))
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


@pytest.mark.parametrize("invalid", ["missing", "pending", "denied", "wrong_task", "changed_action"])
def test_approval_cannot_be_bypassed_with_an_id_or_forged_request(tmp_path, monkeypatch, invalid):
    case, _ = make_case(tmp_path)
    eid, tid, job, _, executor = prepare_execution(case, approval=True)
    if invalid != "missing":
        approved_task = tid
        if invalid == "wrong_task":
            approved_task = case.tasks.create(eid, TaskSpec(type="test.noop", objective="another"))
        approved_job = job.model_copy(update={"purpose": "different"}) if invalid == "changed_action" else job
        approval_id = case.approvals.request(case.tasks.get(approved_task), approved_job, "test")
        if invalid != "pending":
            case.decide_approval(approval_id, invalid != "denied", actor="tester")
        job = job.model_copy(update={"approval_id": approval_id})
    case.tasks.update(tid, pending_job=job.model_dump())
    forged = AuthorizedExecution(tid, eid, None, job.model_dump_json())

    async def forbidden(*_args, **_kw):
        pytest.fail("invalid approval reached subprocess creation")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    with pytest.raises(AuthorizationDenied):
        asyncio.run(executor.run(forged))


def test_approval_is_bound_to_one_execution(tmp_path):
    case, _ = make_case(tmp_path)
    _, tid, job, authorization, executor = prepare_execution(case, approval=True)
    approval_id = case.approvals.request(case.tasks.get(tid), job, "test")
    case.decide_approval(approval_id, True, actor="tester")
    job = job.model_copy(update={"approval_id": approval_id})
    case.tasks.update(tid, pending_job=job.model_dump())
    request = authorization.authorize(tid, job)
    assert asyncio.run(executor.run(request)).status == "completed"
    with pytest.raises(AuthorizationDenied, match="stale"):
        asyncio.run(executor.run(request))
    assert case.db.one("SELECT COUNT(*) n FROM executions")["n"] == 1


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
