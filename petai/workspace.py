"""Workspace resources; opening existing state never creates or migrates it."""

from collections.abc import Iterator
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


def initialize_workspace(home: str | Path, config: Config | None = None) -> None:
    """Explicit creation/upgrade. Stop the scheduler before upgrading a workspace."""
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    # The same lock excludes dispatch and recovery during schema migration.
    with workspace_lock(home):
        path = home / "petai.toml"
        if not path.exists():
            path.write_text((config or Config()).to_toml())
        db = Database(home / "state.db")
        try:
            db.init_schema()
            (home / "artifacts" / "sha256").mkdir(parents=True, exist_ok=True)
        finally:
            db.close()


@contextmanager
def open_workspace(home: str | Path, *, read_only: bool = False) -> Iterator[Workspace]:
    home = Path(home)
    if not (home / "state.db").is_file():
        message = f"no workspace at {home}; run `petai init` first"
        raise FileNotFoundError(message)
    db = Database.open_existing(home / "state.db", read_only=read_only)
    try:
        yield Workspace(home, db)
    finally:
        db.close()
