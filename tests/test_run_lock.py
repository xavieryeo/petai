import asyncio
import multiprocessing
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import make_case, scope

from petai.models import TaskSpec
from petai.run_lock import SchedulerLocked, WorkspaceMoved, workspace_lock


def _hold_lock(home, ready, stop):
    with workspace_lock(home):
        ready.set()
        stop.wait()


def test_lock_uses_no_file_and_ignores_legacy_lock_deletion(tmp_path):
    legacy = tmp_path / "scheduler.lock"
    with workspace_lock(tmp_path):
        assert not list(tmp_path.iterdir())
        legacy.touch()
        legacy.unlink()
        legacy.touch()
        with pytest.raises(SchedulerLocked), workspace_lock(tmp_path):
            pytest.fail("second lock acquired")
    with workspace_lock(tmp_path):
        pass


def test_aliases_and_renames_of_a_locked_workspace_are_excluded(tmp_path):
    home = tmp_path / "workspace"
    home.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(home, target_is_directory=True)
    moved = tmp_path / "moved"
    with workspace_lock(home) as lease:
        with pytest.raises(SchedulerLocked), workspace_lock(alias):
            pytest.fail("alias acquired lock")
        home.rename(moved)
        with pytest.raises(SchedulerLocked), workspace_lock(moved):
            pytest.fail("renamed workspace acquired lock")
        with pytest.raises(WorkspaceMoved, match="no longer exists"):
            lease.check()


def test_replacement_is_a_new_workspace_and_the_holder_detects_it(tmp_path):
    home = tmp_path / "workspace"
    home.mkdir()
    with workspace_lock(home) as lease:
        lease.check()
        home.rename(tmp_path / "old")
        home.mkdir()
        # A different directory is a different workspace; the old holder must stop.
        with workspace_lock(home):
            pass
        with pytest.raises(WorkspaceMoved, match="different directory"):
            lease.check()


def test_holder_detects_deletion(tmp_path):
    home = tmp_path / "workspace"
    home.mkdir()
    with workspace_lock(home) as lease:
        shutil.rmtree(home)
        with pytest.raises(WorkspaceMoved, match="deleted"):
            lease.check()


def test_failed_acquisition_and_release_close_the_descriptor(tmp_path):
    with workspace_lock(tmp_path) as lease:
        held = lease.fd
        open_fds = len(list(Path("/proc/self/fd").iterdir()))
        with pytest.raises(SchedulerLocked), workspace_lock(tmp_path):
            pytest.fail("second lock acquired")
        assert len(list(Path("/proc/self/fd").iterdir())) == open_fds
    with pytest.raises(OSError):
        os.fstat(held)


def test_lock_is_not_inherited_by_executed_processes(tmp_path):
    with workspace_lock(tmp_path) as lease:
        probe = "import os; print(*os.listdir('/proc/self/fd'))"
        result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)  # noqa: S603
        assert str(lease.fd) not in result.stdout.split()


def test_lock_releases_after_process_kill(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    ready, stop = ctx.Event(), ctx.Event()
    child = ctx.Process(target=_hold_lock, args=(tmp_path, ready, stop))
    child.start()
    try:
        assert ready.wait(10)
        with pytest.raises(SchedulerLocked), workspace_lock(tmp_path):
            pytest.fail("second process acquired lock")
    finally:
        if child.is_alive():
            child.kill()
        child.join(10)
        assert not child.is_alive()
    with workspace_lock(tmp_path):
        pass


@pytest.mark.skipif(shutil.which("unshare") is None, reason="needs util-linux unshare")
def test_lock_excludes_processes_in_another_network_namespace(tmp_path):
    unshare = shutil.which("unshare")
    namespaces = [unshare, "--user", "--map-root-user", "--net"]
    if subprocess.run([*namespaces, sys.executable, "-c", ""], capture_output=True, check=False).returncode:  # noqa: S603
        pytest.skip("unprivileged user and network namespaces unavailable")
    probe = (
        "from pathlib import Path; from petai.run_lock import workspace_lock; "
        f"workspace_lock(Path({str(tmp_path)!r})).__enter__()"
    )
    env = {**os.environ, "PYTHONPATH": str(Path.cwd())}
    with workspace_lock(tmp_path):
        result = subprocess.run(  # noqa: S603
            [*namespaces, sys.executable, "-c", probe], capture_output=True, text=True, env=env, check=False
        )
    assert result.returncode != 0
    assert "SchedulerLocked" in result.stderr


def test_scheduler_stops_and_cancels_work_when_workspace_is_moved(tmp_path):
    case, _ = make_case(tmp_path, responder=lambda _: "ok", delay=30)
    eid = case.create_engagement("e", scope())
    tid = case.tasks.create(eid, TaskSpec(type="test.think", objective="slow"))
    scheduler = case.scheduler()

    async def go():
        run = asyncio.create_task(scheduler.run(until_idle=False))
        while tid not in scheduler.running:
            await asyncio.sleep(0.01)
        case.home.rename(case.home.with_name("moved"))
        with pytest.raises(WorkspaceMoved):
            await asyncio.wait_for(run, 10)
        assert not scheduler.running or all(t.done() for t in scheduler.running.values())

    asyncio.run(go())
