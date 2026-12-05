"""Wires the engines together for one engagement workspace directory."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .artifacts import ArtifactStore
from .config import Config
from .context import ContextResolver
from .db import Database, dumps, loads
from .executor import Executor
from .governor import ResourceGovernor
from .knowledge import KnowledgeBase
from .policy import PolicyEngine, Scope
from .providers.base import Provider
from .router import ModelRouter
from .tasks import TaskRegistry


class Runtime:
    def __init__(self, home: str | Path, config: Config | None = None, providers: dict[str, Provider] | None = None):
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.config = config or Config.load(self.home / "petai.toml")
        self.db = Database(self.home / "state.db")
        self.db.init_schema()
        self.artifacts = ArtifactStore(self.db, self.home / "artifacts")
        self.knowledge = KnowledgeBase(self.db, self.artifacts)
        self.tasks = TaskRegistry(self.db)
        self.governor = ResourceGovernor(self.config, self.db)
        self.providers: dict[str, Provider] = providers or {}
        self.router = ModelRouter(self.config, set(self.providers))
        self.executor = Executor(self.db, self.artifacts, self.config.max_output_bytes)
        self.context = ContextResolver(self.db, self.artifacts, self.knowledge, self.config.context_token_budget)

    # -- engagements & targets -------------------------------------------
    def create_engagement(self, name: str, scope: Scope) -> str:
        with self.db:
            eid = self.db.next_id("ENG")
            self.db.execute(
                "INSERT INTO engagements(id, name, scope_json, created_at) VALUES (?,?,?,?)",
                (eid, name, scope.model_dump_json(), time.time()),
            )
            self.db.event("engagement.created", {"name": name, "scope": scope.model_dump()}, engagement_id=eid)
        return eid

    def update_scope(self, engagement_id: str, scope: Scope) -> None:
        with self.db:
            self.db.execute("UPDATE engagements SET scope_json=? WHERE id=?", (scope.model_dump_json(), engagement_id))
            self.db.event("engagement.scope_updated", scope.model_dump(), engagement_id=engagement_id)

    def scope(self, engagement_id: str) -> Scope:
        row = self.db.one("SELECT scope_json FROM engagements WHERE id=?", (engagement_id,))
        if row is None:
            raise KeyError(engagement_id)
        return Scope.model_validate_json(row["scope_json"])

    def policy(self, engagement_id: str) -> PolicyEngine:
        return PolicyEngine(self.scope(engagement_id))

    def add_target(self, engagement_id: str, address: str, name: str | None = None, weight: int = 1) -> str:
        if not self.policy(engagement_id).host_in_scope(address):
            raise ValueError(f"{address} is not in the engagement scope")
        with self.db:
            tid = self.db.next_id("TGT")
            self.db.execute(
                "INSERT INTO targets(id, engagement_id, name, address, weight, created_at) VALUES (?,?,?,?,?,?)",
                (tid, engagement_id, name or address, address, weight, time.time()),
            )
            self.artifacts.add_node(tid, "asset", engagement_id, {"address": address})
            self.db.event("target.created", {"address": address, "weight": weight}, engagement_id=engagement_id)
        return tid

    # -- approvals ----------------------------------------------------------
    def decide_approval(self, approval_id: str, approved: bool, actor: str) -> None:
        with self.db:
            row = self.db.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
            if row is None or row["status"] != "pending":
                raise ValueError(f"{approval_id} is not pending")
            status = "approved" if approved else "denied"
            self.db.execute(
                "UPDATE approvals SET status=?, decided_by=?, decided_at=? WHERE id=?",
                (status, actor, time.time(), approval_id),
            )
            self.db.event(
                "approval.decided",
                {"id": approval_id, "status": status, "actor": actor},
                task_id=row["task_id"],
                engagement_id=row["engagement_id"],
            )

    def explain(self, task_id: str) -> list[dict[str, Any]]:
        return [
            {"seq": r["seq"], "ts": r["ts"], "kind": r["kind"], **loads(r["data"])}
            for r in self.db.all("SELECT * FROM events WHERE task_id=? ORDER BY seq", (task_id,))
        ]

    def close(self) -> None:
        self.db.close()


__all__ = ["Runtime", "dumps"]
