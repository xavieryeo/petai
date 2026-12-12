"""Knowledge engine: versioned observations justified by precise evidence references.

The artifact graph is what happened; observations are what is believed;
evidence rows say why. Observations are never overwritten: a new version
supersedes the old one, preserving what was believed earlier and why.
"""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import select, update

from .artifacts import ArtifactStore, EvidenceError, sha256_text
from .db import Database
from .orm import Evidence, Observation

STATUSES = {"candidate", "observed", "validated", "rejected", "superseded"}


class KnowledgeBase:
    def __init__(self, db: Database, artifacts: ArtifactStore):
        self.db = db
        self.artifacts = artifacts

    def add_observation(
        self,
        *,
        engagement_id: str,
        statement: str,
        kind: str = "fact",
        target_id: str | None = None,
        task_id: str | None = None,
        data: dict[str, Any] | None = None,
        status: str = "candidate",
        confidence: float | None = None,
        author: str = "runtime",
        evidence: list[dict[str, Any]] | None = None,
        supersedes: str | None = None,
    ) -> str:
        """Create an observation. Each evidence item: {artifact_id, lines|bytes, relationship?}.

        Evidence is validated against the immutable artifact: unknown artifacts or
        out-of-range selectors raise EvidenceError and nothing is written.
        """
        assert status in STATUSES
        prepared = [self._prepare_evidence(e, engagement_id) for e in (evidence or [])]
        with self.db:
            s = self.db.session
            version = 1
            if supersedes:
                old = self.get(supersedes)
                version = old["version"] + 1
                s.execute(update(Observation).where(Observation.id == supersedes).values(status="superseded"))
            obs_id = self.db.next_id("OBS")
            s.add(
                Observation(
                    id=obs_id,
                    engagement_id=engagement_id,
                    target_id=target_id,
                    task_id=task_id,
                    kind=kind,
                    statement=statement,
                    data=data or {},
                    status=status,
                    confidence=confidence,
                    version=version,
                    supersedes_id=supersedes,
                    author=author,
                    created_at=time.time(),
                )
            )
            self.artifacts.add_node(obs_id, "observation", engagement_id, {"kind": kind, "statement": statement[:200]})
            if supersedes:
                self.artifacts.link(obs_id, supersedes, "supersedes")
            for art_id, selector, excerpt_hash, rel in prepared:
                s.add(
                    Evidence(
                        id=self.db.next_id("EVD"),
                        observation_id=obs_id,
                        artifact_id=art_id,
                        selector=selector,
                        excerpt_sha256=excerpt_hash,
                        relationship=rel,
                        created_at=time.time(),
                    )
                )
                self.artifacts.link(art_id, obs_id, rel)
            self.db.event(
                "observation.created",
                {"id": obs_id, "status": status, "author": author, "evidence": len(prepared)},
                task_id=task_id,
                engagement_id=engagement_id,
            )
        return obs_id

    def _prepare_evidence(self, item: dict[str, Any], engagement_id: str):
        art_id = item.get("artifact_id")
        if not art_id or not self.artifacts.exists(art_id):
            raise EvidenceError(f"evidence references unknown artifact {art_id!r}")
        if self.artifacts.get(art_id)["engagement_id"] != engagement_id:
            raise EvidenceError(f"artifact {art_id} belongs to another engagement")
        if "lines" in item:
            selector = {"lines": [int(item["lines"][0]), int(item["lines"][1])]}
        elif "bytes" in item:
            selector = {"bytes": [int(item["bytes"][0]), int(item["bytes"][1])]}
        else:
            selector = {"bytes": [0, self.artifacts.get(art_id)["size_bytes"]]}
        excerpt = self.artifacts.excerpt(art_id, selector)
        rel = item.get("relationship", "supports")
        if rel not in ("supports", "contradicts"):
            raise EvidenceError(f"bad evidence relationship {rel!r}")
        return art_id, selector, sha256_text(excerpt), rel

    def set_status(self, obs_id: str, status: str, *, actor: str, reason: str = "") -> None:
        assert status in STATUSES
        with self.db:
            observation = self.db.session.get(Observation, obs_id)
            if observation is None:
                raise KeyError(obs_id)
            observation.status = status
            self.db.event(
                "observation.status",
                {"id": obs_id, "status": status, "actor": actor, "reason": reason},
                task_id=observation.task_id,
                engagement_id=observation.engagement_id,
            )

    def get(self, obs_id: str) -> dict[str, Any]:
        with self.db.read() as s:
            observation = s.get(Observation, obs_id)
            if observation is None:
                raise KeyError(obs_id)
            return observation.to_dict()

    def query(
        self,
        engagement_id: str,
        *,
        target_id: str | None = None,
        kind: str | None = None,
        kinds: tuple[str, ...] | None = None,
        exclude_target_id: str | None = None,
        statuses: tuple[str, ...] = ("candidate", "observed", "validated"),
    ) -> list[dict[str, Any]]:
        stmt = select(Observation).where(Observation.engagement_id == engagement_id, Observation.status.in_(statuses))
        if target_id:
            stmt = stmt.where(Observation.target_id == target_id)
        if exclude_target_id:
            stmt = stmt.where(Observation.target_id != exclude_target_id)
        if kind:
            stmt = stmt.where(Observation.kind == kind)
        if kinds:
            stmt = stmt.where(Observation.kind.in_(kinds))
        with self.db.read() as s:
            return [o.to_dict() for o in s.scalars(stmt.order_by(Observation.created_at.desc()))]

    def for_task(self, task_id: str) -> list[dict[str, Any]]:
        with self.db.read() as s:
            return [o.to_dict() for o in s.scalars(select(Observation).where(Observation.task_id == task_id))]

    def evidence_for(self, obs_id: str) -> list[dict[str, Any]]:
        with self.db.read() as s:
            return [e.to_dict() for e in s.scalars(select(Evidence).where(Evidence.observation_id == obs_id))]

    def verify(self, obs_id: str) -> list[str]:
        """Re-check every evidence excerpt against immutable content. Returns problems."""
        problems = []
        for ev in self.evidence_for(obs_id):
            try:
                text = self.artifacts.excerpt(ev["artifact_id"], ev["selector"])
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{ev['id']}: {exc}")
                continue
            if sha256_text(text) != ev["excerpt_sha256"]:
                problems.append(f"{ev['id']}: excerpt hash mismatch")
        return problems
