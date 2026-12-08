"""Exclusive workspace ownership, shared by scheduling and explicit migrations.

The lock is a BSD ``flock`` on a descriptor for the workspace directory itself.
It is attached to the directory's inode, so symlink aliases, bind mounts and
renames of a locked workspace all conflict, and it works across network, PID
and mount namespaces that share the filesystem. There is no lock file to delete.
The kernel releases it when the descriptor closes, including on a crash.

The lock coordinates cooperating PETAI processes. It is not an authorization
boundary: protect the workspace from unauthorised writes and replacement.
"""

import fcntl
import os
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


class SchedulerLocked(Exception):
    pass


class WorkspaceMoved(Exception):
    """The locked directory is no longer the one at the workspace path."""


@dataclass(frozen=True)
class WorkspaceLease:
    path: Path
    fd: int
    dev: int
    ino: int

    def check(self) -> None:
        """Fail if the locked directory was deleted, moved or replaced at its path.

        Components still address the workspace by path (SQLite, artifacts), so a
        scheduler must stop rather than continue against a different directory.
        """
        if os.fstat(self.fd).st_nlink == 0:
            message = f"workspace {self.path} was deleted while locked"
            raise WorkspaceMoved(message)
        try:
            current = self.path.stat()
        except FileNotFoundError:
            message = f"workspace {self.path} no longer exists at its path"
            raise WorkspaceMoved(message) from None
        if (current.st_dev, current.st_ino) != (self.dev, self.ino):
            message = f"workspace {self.path} now refers to a different directory"
            raise WorkspaceMoved(message)


@contextmanager
def workspace_lock(home: Path) -> Generator[WorkspaceLease]:
    path = Path(home).resolve(strict=True)
    # Raises NotADirectoryError for a file. Never inherited by executed tools.
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            message = "another scheduler or migration is running on this workspace"
            raise SchedulerLocked(message) from exc
        info = os.fstat(fd)
        lease = WorkspaceLease(path, fd, info.st_dev, info.st_ino)
        # Covers a replacement between resolving the path and opening it.
        lease.check()
        yield lease
    finally:
        os.close(fd)
