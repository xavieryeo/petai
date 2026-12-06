"""Exclusive workspace lock, shared by scheduling and explicit migrations."""

import errno
import hashlib
import os
import socket
import stat
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path


class SchedulerLocked(Exception):
    pass


def _addresses(home: Path) -> tuple[bytes, bytes]:
    home = home.resolve(strict=True)
    info = home.stat()
    if not stat.S_ISDIR(info.st_mode):
        message = f"workspace is not a directory: {home}"
        raise NotADirectoryError(message)
    path_hash = hashlib.sha256(os.fsencode(home)).hexdigest().encode("ascii")
    identity = f"{info.st_dev}:{info.st_ino}".encode("ascii")
    return b"\0petai.workspace.path." + path_hash, b"\0petai.workspace.inode." + identity


@contextmanager
def workspace_lock(home: Path) -> Iterator[None]:
    """Reserve kernel addresses for the workspace path and directory identity.

    All participants must share a Linux network namespace. Neither address has
    a filesystem entry. The second address also excludes aliases and renames.
    """
    if sys.platform != "linux":
        message = "PETAI workspace locking requires Linux abstract Unix sockets"
        raise RuntimeError(message)
    with ExitStack() as stack:
        for address in _addresses(home):
            sock = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            try:
                sock.bind(address)
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:
                    raise
                message = "another scheduler or migration is running on this workspace"
                raise SchedulerLocked(message) from exc
        yield
