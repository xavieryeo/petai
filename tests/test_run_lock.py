import multiprocessing
import socket

import pytest

from petai.run_lock import SchedulerLocked, workspace_lock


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


def test_workspace_aliases_and_renames_are_excluded(tmp_path):
    home = tmp_path / "workspace"
    home.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(home, target_is_directory=True)
    moved = tmp_path / "moved"
    with workspace_lock(home):
        with pytest.raises(SchedulerLocked), workspace_lock(alias):
            pytest.fail("alias acquired lock")
        home.rename(moved)
        home.mkdir()
        with pytest.raises(SchedulerLocked), workspace_lock(moved):
            pytest.fail("renamed workspace acquired lock")
        with pytest.raises(SchedulerLocked), workspace_lock(home):
            pytest.fail("replacement workspace acquired lock")
    with workspace_lock(moved), workspace_lock(home):
        pass


def test_failed_lock_acquisition_closes_sockets(tmp_path, monkeypatch):
    sockets = []
    original = socket.socket

    def record_socket(*args, **kwargs):
        sock = original(*args, **kwargs)
        sockets.append(sock)
        return sock

    monkeypatch.setattr(socket, "socket", record_socket)
    with workspace_lock(tmp_path):
        with pytest.raises(SchedulerLocked), workspace_lock(tmp_path):
            pytest.fail("second lock acquired")
        assert sockets[-1].fileno() == -1
    assert all(sock.fileno() == -1 for sock in sockets)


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
