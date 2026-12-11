"""Workspace resources; opening existing state never creates or migrates it.

A workspace is one engagement: its database, configuration, artifacts and exports
in one folder. Finishing an engagement means destroying its workspace.
"""

import shutil
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

from .config import Config
from .db import Database
from .run_lock import workspace_lock


@dataclass(frozen=True)
class Workspace:
    home: Path
    db: Database
    preloaded_config: Config | None = field(default=None, repr=False)

    @cached_property
    def config(self) -> Config:
        """Loaded on first use: only scheduling needs it, so a bad petai.toml cannot break other commands."""
        if self.preloaded_config is not None:
            return self.preloaded_config
        return Config.load(self.home / "petai.toml")


class NestedWorkspace(ValueError):
    """A new workspace inside another one, which would take over commands run there."""


def initialize_workspace(home: str | Path, config: Config | None = None) -> None:
    """Explicit creation/upgrade. Stop the scheduler before upgrading a workspace."""
    home = Path(home).resolve()
    if not is_workspace(home) and (outer := find_workspace(home.parent)):
        message = f"{home} is inside workspace {outer}; create the new workspace outside it"
        raise NestedWorkspace(message)
    home.mkdir(parents=True, exist_ok=True)
    # The same lock excludes dispatch and recovery during schema migration.
    with workspace_lock(home):
        path = home / "petai.toml"
        if not path.exists():
            path.write_text((config or Config()).to_toml())
        db = Database(home / "petai.db")
        try:
            db.migrate()
            (home / "artifacts" / "sha256").mkdir(parents=True, exist_ok=True)
        finally:
            db.close()


@contextmanager
def open_workspace(home: str | Path, *, read_only: bool = False) -> Generator[Workspace]:
    home = Path(home)
    if not (home / "petai.db").is_file():
        message = f"no workspace at {home}; run `petai init` first"
        raise FileNotFoundError(message)
    db = Database.open_existing(home / "petai.db", read_only=read_only)
    try:
        yield Workspace(home, db)
    finally:
        db.close()


# Everything PETAI creates in a workspace; `destroy` removes these and nothing else.
WORKSPACE_FILES = ("petai.db", "petai.db-wal", "petai.db-shm", "petai.toml")
WORKSPACE_DIRS = ("artifacts", "exports")


def is_workspace(path: Path) -> bool:
    return (path / "petai.db").is_file()


def find_workspace(start: Path) -> Path | None:
    """The workspace at ``start`` or its nearest parent, the way git finds a repository."""
    start = start.resolve()
    return next((path for path in (start, *start.parents) if is_workspace(path)), None)


class NotAWorkspace(ValueError):
    """A folder `destroy` will not touch."""


@dataclass(frozen=True)
class Destruction:
    home: Path
    owned: list[str]  # PETAI's own files and folders, removed by `destroy`
    kept: list[str]  # anything else in the folder, never removed


def plan_destroy(home: str | Path) -> Destruction:
    """What `destroy` would remove, after checking that ``home`` really is a workspace."""
    given = Path(home)
    if given.is_symlink():
        message = f"{given} is a symbolic link; pass the workspace's real path"
        raise NotAWorkspace(message)
    home = given.resolve()
    if not (is_workspace(home) and (home / "petai.toml").is_file()):
        message = f"{home} is not a PETAI workspace (no petai.db and petai.toml); nothing deleted"
        raise NotAWorkspace(message)
    cwd = Path.cwd().resolve()
    if cwd == home or home in cwd.parents:
        message = f"you are inside {home}; cd out of it first"
        raise NotAWorkspace(message)
    names = WORKSPACE_FILES + WORKSPACE_DIRS
    owned = sorted(p.name for p in home.iterdir() if p.name in names)
    kept = sorted(p.name for p in home.iterdir() if p.name not in names)
    return Destruction(home, owned, kept)


def destroy_workspace(home: str | Path) -> Destruction:
    """Remove a workspace's own files, and the folder if nothing else is in it.

    Holds the workspace lock throughout, so it refuses while a scheduler or a
    migration is running there. Files that PETAI did not create are kept.
    """
    plan = plan_destroy(home)
    with workspace_lock(plan.home):
        for name in plan.owned:
            path = plan.home / name
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        if not plan.kept:
            plan.home.rmdir()
    return plan
