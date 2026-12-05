"""Knowledge engine: versioned observations justified by precise evidence references.

The artifact graph is what happened; observations are what is believed;
evidence rows say why. Observations are never overwritten: a new version
supersedes the old one, preserving what was believed earlier and why.
"""

from __future__ import annotations

import time
from typing import Any

from .artifacts import ArtifactStore, EvidenceError, sha256_text
from .db import Database, dumps, loads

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
            version = 1
            if supersedes:
                old = self.get(supersedes)
                version = old["version"] + 1
                self.db.execute("UPDATE observations SET status='superseded' WHERE id=?", (supersedes,))
            obs_id = self.db.next_id("OBS")
            self.db.execute(
                "INSERT INTO observations(id, engagement_id, target_id, task_id, kind, statement, data,"
                " status, confidence, version, supersedes_id, author, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    obs_id,
                    engagement_id,
                    target_id,
                    task_id,
                    kind,
                    statement,
                    dumps(data or {}),
                    status,
                    confidence,
                    version,
                    supersedes,
                    author,
                    time.time(),
                ),
            )
            self.artifacts.add_node(obs_id, "observation", engagement_id, {"kind": kind, "statement": statement[:200]})
            if supersedes:
                self.artifacts.link(obs_id, supersedes, "supersedes")
            for art_id, selector, excerpt_hash, rel in prepared:
                ev_id = self.db.next_id("EVD")
                self.db.execute(
                    "INSERT INTO evidence(id, observation_id, artifact_id, selector, excerpt_sha256,"
                    " relationship, created_at) VALUES (?,?,?,?,?,?,?)",
                    (ev_id, obs_id, art_id, dumps(selector), excerpt_hash, rel, time.time()),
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
            row = self.db.one("SELECT engagement_id, task_id FROM observations WHERE id=?", (obs_id,))
            self.db.execute("UPDATE observations SET status=? WHERE id=?", (status, obs_id))
            self.db.event(
                "observation.status",
                {"id": obs_id, "status": status, "actor": actor, "reason": reason},
                task_id=row["task_id"],
                engagement_id=row["engagement_id"],
            )

    def get(self, obs_id: str) -> dict[str, Any]:
        row = self.db.one("SELECT * FROM observations WHERE id=?", (obs_id,))
        if row is None:
            raise KeyError(obs_id)
        return _row(row)

    def query(
        self,
        engagement_id: str,
        *,
        target_id: str | None = None,
        kind: str | None = None,
        statuses: tuple[str, ...] = ("candidate", "observed", "validated"),
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        q = f"SELECT * FROM observations WHERE engagement_id=? AND status IN ({','.join('?' * len(statuses))})"
        args: list[Any] = [engagement_id, *statuses]
        if target_id:
            q += " AND target_id=?"
            args.append(target_id)
        if kind:
            q += " AND kind=?"
            args.append(kind)
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        return [_row(r) for r in self.db.all(q, tuple(args))]

    def evidence_for(self, obs_id: str) -> list[dict[str, Any]]:
        return [
            {**dict(r), "selector": loads(r["selector"])}
            for r in self.db.all("SELECT * FROM evidence WHERE observation_id=?", (obs_id,))
        ]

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


def _row(row) -> dict[str, Any]:
    d = dict(row)
    d["data"] = loads(d["data"], {})
    return d
