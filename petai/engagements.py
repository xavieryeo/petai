"""Engagement scope and target operations, independent of execution."""

import time
import tomllib
from importlib.resources import files
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import delete, func, or_, select, update

from .artifacts import ArtifactStore
from .db import Database
from .models import TERMINAL
from .orm import (
    Edge,
    Engagement,
    Event,
    Evidence,
    Execution,
    Invocation,
    Node,
    Observation,
    Target,
    Task,
)
from .policy import PolicyEngine, Scope


class EngagementFile(BaseModel):
    """An engagement as people write it: a TOML file with a name and a [scope] table.

    The database stays the source of truth and the journal records every change; the
    file is only how a person describes the engagement to create or update it.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    scope: Scope


class EngagementFileError(ValueError):
    """An engagement file that cannot be read or is not a valid engagement."""


def engagement_template() -> str:
    """The commented starting point that `petai engagement template` writes."""
    return files("petai").joinpath("templates", "engagement.toml").read_text()


def write_engagement_template(path: str | Path) -> None:
    path = Path(path)
    try:
        with path.open("x") as f:  # never overwrite: the file may hold a real engagement
            f.write(engagement_template())
    except FileExistsError as exc:
        message = f"{path} already exists; choose another file name"
        raise EngagementFileError(message) from exc
    except OSError as exc:
        message = f"cannot write engagement file {path}: {exc.strerror or exc}"
        raise EngagementFileError(message) from exc


def load_engagement_file(path: str | Path) -> EngagementFile:
    path = Path(path)
    if path.suffix.lower() == ".json":
        message = f"{path}: engagement files are TOML now; `petai engagement template --file FILE` writes one to edit"
        raise EngagementFileError(message)
    try:
        engagement = _parse_engagement(path.read_text())
    except OSError as exc:
        message = f"cannot read engagement file {path}: {exc.strerror or exc}"
        raise EngagementFileError(message) from exc
    except tomllib.TOMLDecodeError as exc:
        message = f"engagement file {path} is not valid TOML: {exc}"
        raise EngagementFileError(message) from exc
    except ValidationError as exc:
        message = f"engagement file {path} is not a valid engagement:\n{exc}"
        raise EngagementFileError(message) from exc
    # Compare what the file means, not its bytes: comments, spacing and key order
    # do not make the template's placeholder engagement any less of a placeholder.
    if engagement.model_dump() == _parse_engagement(engagement_template()).model_dump():
        message = f"{path} is the unedited template from `petai engagement template`; set its name and [scope] first"
        raise EngagementFileError(message)
    return engagement


def _parse_engagement(text: str) -> EngagementFile:
    return EngagementFile.model_validate(tomllib.loads(text))


class EngagementStateError(ValueError):
    """An engagement in the wrong state for the change asked of it."""


class EngagementArchived(EngagementStateError):
    """A change to an archived engagement, which accepts none until it is restored."""

    def __init__(self, engagement_id: str):
        restore = f"petai -e {engagement_id} engagement restore"
        super().__init__(f"engagement {engagement_id} is archived; restore it first with `{restore}`")


class EngagementBusy(EngagementStateError):
    """An engagement with unfinished tasks, which cannot be deleted yet."""


class EngagementService:
    def __init__(self, db: Database):
        self.db = db

    def create_engagement(self, name: str, scope: Scope) -> str:
        with self.db:
            eid = self.db.next_id("ENG")
            self.db.session.add(
                Engagement(id=eid, name=name, scope_json=scope.model_dump_json(), created_at=time.time())
            )
            self.db.event("engagement.created", {"name": name, "scope": scope.model_dump()}, engagement_id=eid)
        return eid

    def update_scope(self, engagement_id: str, scope: Scope) -> Scope:
        """Replace the scope and journal old and new; return the scope that was replaced."""
        with self.db:
            engagement = self._active(engagement_id)  # KeyError or EngagementArchived, before any write
            old = Scope.model_validate_json(engagement.scope_json)
            engagement.scope_json = scope.model_dump_json()
            self.db.event(
                "engagement.scope_updated",
                {"old": old.model_dump(), "new": scope.model_dump()},
                engagement_id=engagement_id,
            )
        return old

    def update(self, engagement_id: str, *, name: str, scope: Scope) -> dict[str, Any]:
        """Make the engagement match a name and scope; journal what changed; return the old values."""
        with self.db:
            engagement = self._active(engagement_id)  # KeyError or EngagementArchived, before any write
            old = {"name": engagement.name, "scope": Scope.model_validate_json(engagement.scope_json).model_dump()}
            if scope.model_dump() != old["scope"]:
                self.update_scope(engagement_id, scope)
            if name != old["name"]:
                engagement.name = name
                self.db.event("engagement.renamed", {"old": old["name"], "new": name}, engagement_id=engagement_id)
        return old

    def exists(self, engagement_id: str) -> bool:
        with self.db.read() as s:
            return s.get(Engagement, engagement_id) is not None

    def latest_id(self) -> str | None:
        """The most recent active engagement: an archived one is never the default."""
        with self.db.read() as s:
            return s.scalar(
                select(Engagement.id)
                .where(Engagement.archived_at.is_(None))
                .order_by(Engagement.created_at.desc())
                .limit(1)
            )

    def list(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        stmt = select(Engagement).order_by(Engagement.created_at)
        if not include_archived:
            stmt = stmt.where(Engagement.archived_at.is_(None))
        with self.db.read() as s:
            return [
                {"id": e.id, "name": e.name, "created_at": e.created_at, "archived_at": e.archived_at}
                for e in s.scalars(stmt)
            ]

    def get(self, engagement_id: str) -> dict:
        with self.db.read():
            engagement = self._engagement(engagement_id)
        return {
            "id": engagement.id,
            "name": engagement.name,
            "created_at": engagement.created_at,
            "archived_at": engagement.archived_at,
            "scope": Scope.model_validate_json(engagement.scope_json).model_dump(),
        }

    def scope(self, engagement_id: str) -> Scope:
        with self.db.read():
            return Scope.model_validate_json(self._engagement(engagement_id).scope_json)

    def policy(self, engagement_id: str) -> PolicyEngine:
        return PolicyEngine(self.scope(engagement_id))

    def add_target(
        self, engagement_id: str, address: str, name: str | None = None, weight: int = 1, *, artifacts: ArtifactStore
    ) -> str:
        if not self.policy(engagement_id).host_in_scope(address):
            message = f"{address} is not in the engagement scope"
            raise ValueError(message)
        with self.db:
            self._active(engagement_id)
            tid = self.db.next_id("TGT")
            self.db.session.add(
                Target(
                    id=tid,
                    engagement_id=engagement_id,
                    name=name or address,
                    address=address,
                    weight=weight,
                    created_at=time.time(),
                )
            )
            artifacts.add_node(tid, "asset", engagement_id, {"address": address})
            self.db.event("target.created", {"address": address, "weight": weight}, engagement_id=engagement_id)
        return tid

    def target(self, target_id: str | None) -> dict[str, Any] | None:
        if target_id is None:
            return None
        with self.db.read() as s:
            target = s.get(Target, target_id)
            return target.to_dict() if target else None

    def targets(self, engagement_id: str) -> list[dict[str, Any]]:
        with self.db.read() as s:
            return [t.to_dict() for t in s.scalars(select(Target).where(Target.engagement_id == engagement_id))]

    # -- delete -----------------------------------------------------------
    def contents(self, engagement_id: str) -> dict[str, int]:
        """How many rows of each kind belong to the engagement: what a purge would remove."""
        with self.db.read() as s:
            self._engagement(engagement_id)
            return self._contents(s, engagement_id)

    def check_deletable(self, engagement_id: str, *, purge: bool) -> None:
        """Raise what `archive` or `purge` would raise, without changing anything."""
        with self.db.read():
            if not purge:
                self._not_yet_archived(engagement_id)
            self._ensure_idle(engagement_id)

    def archive(self, engagement_id: str) -> dict[str, Any]:
        """Hide the engagement and refuse further changes to it; keep all of its data."""
        with self.db:
            engagement = self._not_yet_archived(engagement_id)
            self._ensure_idle(engagement_id)
            engagement.archived_at = time.time()
            self.db.event("engagement.archived", {"name": engagement.name}, engagement_id=engagement_id)
        return self.get(engagement_id)

    def restore(self, engagement_id: str) -> dict[str, Any]:
        with self.db:
            engagement = self._engagement(engagement_id)
            if engagement.archived_at is None:
                message = f"engagement {engagement_id} is not archived"
                raise EngagementStateError(message)
            engagement.archived_at = None
            self.db.event("engagement.restored", {"name": engagement.name}, engagement_id=engagement_id)
        return self.get(engagement_id)

    def purge(self, engagement_id: str, *, artifacts: ArtifactStore) -> dict[str, int]:
        """Delete the engagement and everything recorded under it; return what was removed.

        The journal is kept: its events for this engagement stay, followed by an
        `engagement.purged` event with the name, scope and counts. Artifact blobs that
        no remaining engagement refers to are removed from disk afterwards.
        """
        with self.db:
            s = self.db.session
            engagement = self._engagement(engagement_id)
            self._ensure_idle(engagement_id)
            counts = self._contents(s, engagement_id)
            snapshot = {"name": engagement.name, "scope": Scope.model_validate_json(engagement.scope_json).model_dump()}
            nodes = select(Node.id).where(Node.engagement_id == engagement_id)
            observations = select(Observation.id).where(Observation.engagement_id == engagement_id)
            # Children before parents, so foreign keys hold after every statement.
            s.execute(delete(Evidence).where(Evidence.observation_id.in_(observations)))
            s.execute(delete(Observation).where(Observation.engagement_id == engagement_id))
            s.execute(delete(Edge).where(or_(Edge.source_id.in_(nodes), Edge.destination_id.in_(nodes))))
            s.execute(delete(Node).where(Node.engagement_id == engagement_id))
            s.execute(delete(Invocation).where(Invocation.engagement_id == engagement_id))
            s.execute(delete(Execution).where(Execution.engagement_id == engagement_id))
            # Detach subtasks first: SQLite checks the parent_id key row by row.
            s.execute(update(Task).where(Task.engagement_id == engagement_id).values(parent_id=None))
            s.execute(delete(Task).where(Task.engagement_id == engagement_id))
            s.execute(delete(Target).where(Target.engagement_id == engagement_id))
            s.execute(delete(Engagement).where(Engagement.id == engagement_id))
            self.db.event("engagement.purged", snapshot | {"removed": counts}, engagement_id=engagement_id)
        counts["blobs"] = artifacts.remove_unreferenced_blobs()
        return counts

    def _ensure_idle(self, engagement_id: str) -> None:
        s = self.db.session
        unfinished = s.scalar(
            select(func.count())
            .select_from(Task)
            .where(Task.engagement_id == engagement_id, Task.state.not_in([state.value for state in TERMINAL]))
        )
        if unfinished:
            message = (
                f"engagement {engagement_id} has {unfinished} unfinished task(s); "
                "cancel them (`petai task cancel ID`) and let `petai run` finish first"
            )
            raise EngagementBusy(message)

    @staticmethod
    def _contents(s, engagement_id: str) -> dict[str, int]:
        def count(model, *where) -> int:
            return s.scalar(select(func.count()).select_from(model).where(*where))

        observations = select(Observation.id).where(Observation.engagement_id == engagement_id)
        return {
            "targets": count(Target, Target.engagement_id == engagement_id),
            "tasks": count(Task, Task.engagement_id == engagement_id),
            "executions": count(Execution, Execution.engagement_id == engagement_id),
            "invocations": count(Invocation, Invocation.engagement_id == engagement_id),
            "observations": count(Observation, Observation.engagement_id == engagement_id),
            "evidence": count(Evidence, Evidence.observation_id.in_(observations)),
            "nodes": count(Node, Node.engagement_id == engagement_id),
            "events_kept": count(Event, Event.engagement_id == engagement_id),
        }

    def _not_yet_archived(self, engagement_id: str) -> Engagement:
        engagement = self._engagement(engagement_id)
        if engagement.archived_at is not None:
            message = f"engagement {engagement_id} is already archived; add --purge to remove it and its data"
            raise EngagementStateError(message)
        return engagement

    def _active(self, engagement_id: str) -> Engagement:
        engagement = self._engagement(engagement_id)
        if engagement.archived_at is not None:
            raise EngagementArchived(engagement_id)
        return engagement

    def _engagement(self, engagement_id: str) -> Engagement:
        engagement = self.db.session.get(Engagement, engagement_id)
        if engagement is None:
            raise KeyError(engagement_id)
        return engagement
