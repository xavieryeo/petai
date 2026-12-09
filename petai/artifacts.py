"""Artifact engine: immutable, content-addressed evidence plus a typed provenance graph.

The artifact graph records *what happened*. It is written by the runtime,
never by a model, so provenance edges cannot be hallucinated.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, literal, select
from sqlalchemy.dialects.sqlite import insert

from .db import Database
from .orm import Blob, Edge, Node

RELATIONSHIPS = {
    "produced",  # execution/invocation -> artifact
    "consumed",  # execution/invocation -> artifact
    "derived_from",  # artifact -> artifact
    "supports",  # artifact -> observation
    "contradicts",  # artifact -> observation
    "supersedes",  # observation -> older observation
    "interpreted_by",  # artifact -> invocation
    "spawned",  # task -> child task
    "targets",  # task -> target
    "references",  # report -> finding
    "performed",  # task -> execution/invocation
}


class ArtifactStore:
    def __init__(self, db: Database, root: Path):
        self.db = db
        self.root = Path(root)

    # -- blobs ----------------------------------------------------------
    def _put_blob(self, content: bytes, mime_type: str) -> str:
        digest = hashlib.sha256(content).hexdigest()
        path = self.root / "sha256" / digest[:2] / digest
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(content)
            tmp.replace(path)
            path.chmod(0o444)
        with self.db:
            self.db.session.execute(
                insert(Blob)
                .values(
                    content_hash=digest,
                    storage_path=str(path.relative_to(self.root)),
                    size_bytes=len(content),
                    mime_type=mime_type,
                    created_at=time.time(),
                )
                .on_conflict_do_nothing()
            )
        return digest

    def remove_unreferenced_blobs(self) -> int:
        """Delete blobs that no artifact refers to, rows and files; return how many.

        Blobs are shared by content, so this runs after a purge rather than deleting
        an engagement's blobs directly. Callers hold the workspace lock, so no
        scheduler is writing a blob whose artifact is not yet recorded.
        """
        sha256 = func.json_extract(Node.meta, "$.sha256")
        referenced = select(sha256).where(Node.type == "artifact", sha256.is_not(None))
        with self.db:
            s = self.db.session
            orphans = s.execute(
                select(Blob.content_hash, Blob.storage_path).where(Blob.content_hash.not_in(referenced))
            ).all()
            s.execute(delete(Blob).where(Blob.content_hash.in_([digest for digest, _ in orphans])))
        for _, storage_path in orphans:
            (self.root / storage_path).unlink(missing_ok=True)
        return len(orphans)

    def read_bytes(self, artifact_id: str) -> bytes:
        meta = self.get(artifact_id)
        with self.db.read() as s:
            storage_path = s.scalar(select(Blob.storage_path).where(Blob.content_hash == meta["sha256"]))
        data = (self.root / storage_path).read_bytes()
        if hashlib.sha256(data).hexdigest() != meta["sha256"]:
            raise IntegrityError(f"{artifact_id}: blob content does not match recorded hash")
        return data

    def read_text(self, artifact_id: str) -> str:
        return self.read_bytes(artifact_id).decode("utf-8", errors="replace")

    # -- artifacts ------------------------------------------------------
    def put(
        self,
        content: bytes | str,
        *,
        type: str,
        engagement_id: str,
        mime_type: str = "text/plain",
        producer_id: str | None = None,
        target_id: str | None = None,
        trust_level: str = "untrusted",
        extra: dict[str, Any] | None = None,
    ) -> str:
        if isinstance(content, str):
            content = content.encode()
        with self.db:
            digest = self._put_blob(content, mime_type)
            art_id = self.db.next_id("ART")
            meta = {
                "type": type,
                "sha256": digest,
                "size_bytes": len(content),
                "mime_type": mime_type,
                "producer_id": producer_id,
                "target_id": target_id,
                "trust_level": trust_level,
                "schema_version": 1,
                **(extra or {}),
            }
            self.add_node(art_id, "artifact", engagement_id, meta)
            if producer_id:
                self.link(producer_id, art_id, "produced")
        return art_id

    def put_json(self, obj: Any, **kw: Any) -> str:
        return self.put(json.dumps(obj, indent=2, default=str), mime_type="application/json", **kw)

    def get(self, artifact_id: str) -> dict[str, Any]:
        with self.db.read() as s:
            node = s.scalar(select(Node).where(Node.id == artifact_id, Node.type == "artifact"))
        if node is None:
            raise KeyError(artifact_id)
        return {"id": node.id, "engagement_id": node.engagement_id, "created_at": node.created_at, **node.meta}

    def exists(self, artifact_id: str) -> bool:
        with self.db.read() as s:
            return s.scalar(select(Node.id).where(Node.id == artifact_id, Node.type == "artifact")) is not None

    def node(self, node_id: str) -> dict[str, Any] | None:
        """Any graph node: artifact, task, execution, invocation, observation or asset."""
        with self.db.read() as s:
            node = s.get(Node, node_id)
            return node.to_dict() if node else None

    # -- graph ----------------------------------------------------------
    def add_node(self, node_id: str, type: str, engagement_id: str, metadata: dict[str, Any]) -> None:
        with self.db:
            self.db.session.add(
                Node(id=node_id, type=type, engagement_id=engagement_id, meta=metadata, created_at=time.time())
            )

    def link(self, source: str, destination: str, relationship: str) -> None:
        if relationship not in RELATIONSHIPS:
            raise ValueError(f"unknown relationship {relationship!r}")
        with self.db:
            self.db.session.execute(
                insert(Edge)
                .values(source_id=source, destination_id=destination, relationship=relationship, created_at=time.time())
                .on_conflict_do_nothing()
            )

    def edges_from(self, node_id: str, relationship: str | None = None) -> list[tuple[str, str]]:
        stmt = select(Edge.destination_id, Edge.relationship).where(Edge.source_id == node_id)
        if relationship:
            stmt = stmt.where(Edge.relationship == relationship)
        with self.db.read() as s:
            return [(r[0], r[1]) for r in s.execute(stmt)]

    def edges_to(self, node_id: str, relationship: str | None = None) -> list[tuple[str, str]]:
        stmt = select(Edge.source_id, Edge.relationship).where(Edge.destination_id == node_id)
        if relationship:
            stmt = stmt.where(Edge.relationship == relationship)
        with self.db.read() as s:
            return [(r[0], r[1]) for r in s.execute(stmt)]

    def lineage(self, node_id: str, max_depth: int = 20) -> list[dict[str, Any]]:
        """Walk provenance backwards (recursive CTE) from a node."""
        up = select(literal(node_id).label("id"), literal(0).label("depth")).cte("up", recursive=True)
        up = up.union(
            select(Edge.source_id, up.c.depth + 1)
            .join(up, Edge.destination_id == up.c.id)
            .where(up.c.depth < max_depth)
        )
        depth = func.min(up.c.depth).label("depth")
        with self.db.read() as s:
            rows = s.execute(select(up.c.id, depth).group_by(up.c.id).order_by(depth))
            return [{"id": r.id, "depth": r.depth} for r in rows]

    # -- excerpts ---------------------------------------------------------
    def excerpt(self, artifact_id: str, selector: dict[str, Any]) -> str:
        if "lines" in selector:
            start, end = selector["lines"]
            lines = self.read_text(artifact_id).splitlines()
            if start < 1 or end < start or end > len(lines):
                raise EvidenceError(f"{artifact_id}: line range {start}-{end} out of bounds (1-{len(lines)})")
            return "\n".join(lines[start - 1 : end])
        if "bytes" in selector:
            start, end = selector["bytes"]
            data = self.read_bytes(artifact_id)
            if start < 0 or end <= start or end > len(data):
                raise EvidenceError(f"{artifact_id}: byte range {start}-{end} out of bounds")
            return data[start:end].decode("utf-8", errors="replace")
        raise EvidenceError(f"unsupported selector {selector}")


class IntegrityError(Exception):
    pass


class EvidenceError(Exception):
    pass


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()
