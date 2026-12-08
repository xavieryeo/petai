"""Engagement scope and target operations, independent of execution."""

import time
from typing import Any

from sqlalchemy import select

from .artifacts import ArtifactStore
from .db import Database
from .orm import Engagement, Target
from .policy import PolicyEngine, Scope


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
            engagement = self._engagement(engagement_id)  # KeyError for an unknown engagement, before any write
            old = Scope.model_validate_json(engagement.scope_json)
            engagement.scope_json = scope.model_dump_json()
            self.db.event(
                "engagement.scope_updated",
                {"old": old.model_dump(), "new": scope.model_dump()},
                engagement_id=engagement_id,
            )
        return old

    def exists(self, engagement_id: str) -> bool:
        with self.db.read() as s:
            return s.get(Engagement, engagement_id) is not None

    def latest_id(self) -> str | None:
        with self.db.read() as s:
            return s.scalar(select(Engagement.id).order_by(Engagement.created_at.desc()).limit(1))

    def list(self) -> list[dict[str, Any]]:
        with self.db.read() as s:
            return [
                {"id": e.id, "name": e.name, "created_at": e.created_at}
                for e in s.scalars(select(Engagement).order_by(Engagement.created_at))
            ]

    def get(self, engagement_id: str) -> dict:
        with self.db.read():
            engagement = self._engagement(engagement_id)
        return {
            "id": engagement.id,
            "name": engagement.name,
            "created_at": engagement.created_at,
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
