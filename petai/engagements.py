"""Engagement scope and target operations, independent of execution."""

import time

from .artifacts import ArtifactStore
from .db import Database
from .policy import PolicyEngine, Scope


class EngagementService:
    def __init__(self, db: Database):
        self.db = db

    def create_engagement(self, name: str, scope: Scope) -> str:
        with self.db:
            eid = self.db.next_id("ENG")
            self.db.execute(
                "INSERT INTO engagements(id, name, scope_json, created_at) VALUES (?,?,?,?)",
                (eid, name, scope.model_dump_json(), time.time()),
            )
            self.db.event("engagement.created", {"name": name, "scope": scope.model_dump()}, engagement_id=eid)
        return eid

    def update_scope(self, engagement_id: str, scope: Scope) -> Scope:
        """Replace the scope and journal old and new; return the scope that was replaced."""
        with self.db:
            old = self.scope(engagement_id)  # KeyError for an unknown engagement, before any write
            self.db.execute("UPDATE engagements SET scope_json=? WHERE id=?", (scope.model_dump_json(), engagement_id))
            self.db.event(
                "engagement.scope_updated",
                {"old": old.model_dump(), "new": scope.model_dump()},
                engagement_id=engagement_id,
            )
        return old

    def get(self, engagement_id: str) -> dict:
        row = self.db.one("SELECT id, name, created_at, scope_json FROM engagements WHERE id=?", (engagement_id,))
        if row is None:
            raise KeyError(engagement_id)
        return {
            "id": row["id"],
            "name": row["name"],
            "created_at": row["created_at"],
            "scope": Scope.model_validate_json(row["scope_json"]).model_dump(),
        }

    def scope(self, engagement_id: str) -> Scope:
        row = self.db.one("SELECT scope_json FROM engagements WHERE id=?", (engagement_id,))
        if row is None:
            raise KeyError(engagement_id)
        return Scope.model_validate_json(row["scope_json"])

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
            self.db.execute(
                "INSERT INTO targets(id, engagement_id, name, address, weight, created_at) VALUES (?,?,?,?,?,?)",
                (tid, engagement_id, name or address, address, weight, time.time()),
            )
            artifacts.add_node(tid, "asset", engagement_id, {"address": address})
            self.db.event("target.created", {"address": address, "weight": weight}, engagement_id=engagement_id)
        return tid
