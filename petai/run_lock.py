"""Exclusive workspace lock, shared by scheduling and explicit migrations."""

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class SchedulerLocked(Exception):
    pass


@contextmanager
def workspace_lock(path: Path) -> Iterator[None]:
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            message = "another scheduler or migration is running on this workspace"
            raise SchedulerLocked(message) from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
