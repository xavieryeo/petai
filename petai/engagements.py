"""Engagement scope and target operations, independent of execution."""

import time
import tomllib
from importlib.resources import files
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select

from .artifacts import ArtifactStore
from .db import Database
from .orm import (
    Engagement,
    Target,
)
from .policy import PolicyEngine, Scope


class ScopeFile(BaseModel):
    """A workspace's scope as people write it: a TOML file with a [scope] table.

    The database stays the source of truth and the journal records every change; the
    file is only how a person writes the scope to create the workspace or update it.
    The workspace folder's name is the engagement's name.
    """

    model_config = ConfigDict(extra="forbid")

    scope: Scope


class ScopeFileError(ValueError):
    """A scope file that cannot be read or is not a valid scope."""


def scope_template() -> str:
    """The commented starting point that `petai template` writes."""
    return files("petai").joinpath("templates", "scope.toml").read_text()


def write_scope_template(path: str | Path) -> None:
    path = Path(path)
    try:
        with path.open("x", encoding="utf-8") as f:  # never overwrite: the file may hold a real scope
            f.write(scope_template())
    except FileExistsError as exc:
        message = f"{path} already exists; choose another file name"
        raise ScopeFileError(message) from exc
    except OSError as exc:
        message = f"cannot write scope file {path}: {exc.strerror or exc}"
        raise ScopeFileError(message) from exc


def load_scope_file(path: str | Path) -> ScopeFile:
    path = Path(path)
    if path.suffix.lower() == ".json":
        message = f"{path}: scope files are TOML now; `petai template --file FILE` writes one to edit"
        raise ScopeFileError(message)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        if "name" in data:
            message = (
                f"{path} has a `name`, which scope files no longer have: the workspace folder's name "
                "is the engagement's name. Delete the `name` line."
            )
            raise ScopeFileError(message)
        scope_file = ScopeFile.model_validate(data)
    except OSError as exc:
        message = f"cannot read scope file {path}: {exc.strerror or exc}"
        raise ScopeFileError(message) from exc
    except tomllib.TOMLDecodeError as exc:
        message = f"scope file {path} is not valid TOML: {exc}"
        raise ScopeFileError(message) from exc
    except ValidationError as exc:
        message = f"scope file {path} is not a valid scope:\n{exc}"
        raise ScopeFileError(message) from exc
    # Compare what the file means, not its bytes: comments, spacing and key order
    # do not make the template's placeholder scope any less of a placeholder.
    if scope_file.model_dump() == _parse_scope(scope_template()).model_dump():
        message = f"{path} is the unedited template from `petai template`; set its [scope] first"
        raise ScopeFileError(message)
    return scope_file


def _parse_scope(text: str) -> ScopeFile:
    return ScopeFile.model_validate(tomllib.loads(text))


class EngagementExists(ValueError):
    """A workspace holds one engagement, so one scope; it already has it."""


class EngagementService:
    def __init__(self, db: Database):
        self.db = db

    def create_engagement(self, name: str, scope: Scope) -> str:
        """Create the workspace's engagement; a workspace holds exactly one."""
        with self.db:
            existing = self.db.session.scalar(select(Engagement).limit(1))
            if existing is not None:
                message = "this workspace already has its scope; change it with `petai scope update --file FILE`"
                raise EngagementExists(message)
            eid = self.db.next_id("ENG")
            self.db.session.add(
                Engagement(id=eid, name=name, scope_json=scope.model_dump_json(), created_at=time.time())
            )
            self.db.event("engagement.created", {"name": name, "scope": scope.model_dump()}, engagement_id=eid)
        return eid

    def update_scope(self, engagement_id: str, scope: Scope) -> Scope:
        """Replace the scope and journal old and new; return the scope that was replaced."""
        with self.db:
            engagement = self._engagement(engagement_id)  # KeyError for an unknown engagement, before any write
            old = Scope.model_validate_json(engagement.scope_json)
            engagement.scope_json = scope.model_dump_json()
            self.db.event(
                "engagement.scope_updated",
                {"old": old.model_dump(), "new": scope.model_dump()},
                engagement_id=engagement_id,
            )
        return old

    def update(self, engagement_id: str, scope: Scope) -> Scope:
        """Make the scope match; journal it only if it changed; return the old scope."""
        with self.db:
            old = Scope.model_validate_json(self._engagement(engagement_id).scope_json)  # KeyError before any write
            if scope.model_dump() != old.model_dump():
                self.update_scope(engagement_id, scope)
        return old

    def current_id(self) -> str | None:
        """The workspace's engagement, or None before `petai init --file` created it."""
        with self.db.read() as s:
            ids = list(s.scalars(select(Engagement.id).limit(2)))
        if len(ids) > 1:  # migration 0002 refuses such workspaces; never guess between them
            message = "this workspace holds more than one engagement"
            raise EngagementExists(message)
        return ids[0] if ids else None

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

    def _engagement(self, engagement_id: str) -> Engagement:
        engagement = self.db.session.get(Engagement, engagement_id)
        if engagement is None:
            raise KeyError(engagement_id)
        return engagement
