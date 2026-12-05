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

from .db import Database, dumps, loads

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
        (self.root / "sha256").mkdir(parents=True, exist_ok=True)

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
        self.db.execute(
            "INSERT OR IGNORE INTO blobs(content_hash, storage_path, size_bytes, mime_type, created_at)"
            " VALUES (?,?,?,?,?)",
            (digest, str(path.relative_to(self.root)), len(content), mime_type, time.time()),
        )
        return digest

    def read_bytes(self, artifact_id: str) -> bytes:
        meta = self.get(artifact_id)
        blob = self.db.one("SELECT storage_path FROM blobs WHERE content_hash=?", (meta["sha256"],))
        data = (self.root / blob["storage_path"]).read_bytes()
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
        row = self.db.one("SELECT * FROM nodes WHERE id=? AND type='artifact'", (artifact_id,))
        if row is None:
            raise KeyError(artifact_id)
        return {
            "id": row["id"],
            "engagement_id": row["engagement_id"],
            "created_at": row["created_at"],
            **loads(row["metadata"]),
        }

    def exists(self, artifact_id: str) -> bool:
        return self.db.one("SELECT 1 FROM nodes WHERE id=? AND type='artifact'", (artifact_id,)) is not None

    # -- graph ----------------------------------------------------------
    def add_node(self, node_id: str, type: str, engagement_id: str, metadata: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT INTO nodes(id, type, engagement_id, metadata, created_at) VALUES (?,?,?,?,?)",
            (node_id, type, engagement_id, dumps(metadata), time.time()),
        )

    def link(self, source: str, destination: str, relationship: str) -> None:
        if relationship not in RELATIONSHIPS:
            raise ValueError(f"unknown relationship {relationship!r}")
        self.db.execute(
            "INSERT OR IGNORE INTO edges(source_id, destination_id, relationship, created_at) VALUES (?,?,?,?)",
            (source, destination, relationship, time.time()),
        )

    def edges_from(self, node_id: str, relationship: str | None = None) -> list[tuple[str, str]]:
        q = "SELECT destination_id, relationship FROM edges WHERE source_id=?"
        args: tuple = (node_id,)
        if relationship:
            q += " AND relationship=?"
            args += (relationship,)
        return [(r[0], r[1]) for r in self.db.all(q, args)]

    def edges_to(self, node_id: str, relationship: str | None = None) -> list[tuple[str, str]]:
        q = "SELECT source_id, relationship FROM edges WHERE destination_id=?"
        args: tuple = (node_id,)
        if relationship:
            q += " AND relationship=?"
            args += (relationship,)
        return [(r[0], r[1]) for r in self.db.all(q, args)]

    def lineage(self, node_id: str, max_depth: int = 20) -> list[dict[str, Any]]:
        """Walk provenance backwards (recursive CTE) from a node."""
        rows = self.db.all(
            """
            WITH RECURSIVE up(id, depth) AS (
              SELECT ?, 0
              UNION
              SELECT e.source_id, up.depth + 1 FROM edges e JOIN up ON e.destination_id = up.id
              WHERE up.depth < ?
            )
            SELECT up.id, MIN(up.depth) AS depth FROM up GROUP BY up.id ORDER BY depth
            """,
            (node_id, max_depth),
        )
        return [{"id": r["id"], "depth": r["depth"]} for r in rows]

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
