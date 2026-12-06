"""Workspace resources; opening existing state never creates or migrates it."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .db import Database
from .run_lock import workspace_lock


@dataclass(frozen=True)
class Workspace:
    home: Path
    config: Config
    db: Database


def initialize_workspace(home: str | Path, config: Config | None = None) -> None:
    """Explicit creation/upgrade. Stop the scheduler before upgrading a workspace."""
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    # The same lock excludes dispatch and recovery during schema migration.
    with workspace_lock(home / "scheduler.lock"):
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
    config = Config.load(home / "petai.toml")
    db = Database.open_existing(home / "state.db", read_only=read_only)
    try:
        yield Workspace(home, config, db)
    finally:
        db.close()
