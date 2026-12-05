"""Context engine: builds a bounded, persisted context bundle per invocation.

Store the entire history centrally; pass only relevant history into each
invocation; preserve exactly what was passed for reproducibility.
"""

from __future__ import annotations

import json
from typing import Any

from .artifacts import ArtifactStore
from .db import Database, loads
from .knowledge import KnowledgeBase

EXCERPT_CHARS = 4000


def estimate_tokens(obj: Any) -> int:
    return len(json.dumps(obj, default=str)) // 4


class ContextResolver:
    def __init__(self, db: Database, artifacts: ArtifactStore, knowledge: KnowledgeBase, token_budget: int):
        self.db = db
        self.artifacts = artifacts
        self.knowledge = knowledge
        self.token_budget = token_budget

    def build(
        self, task: dict[str, Any], *, scope: dict[str, Any], extra: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        ancestors = []
        for aid in task["ancestor_ids"]:
            r = self.db.one("SELECT id, type, objective, state FROM tasks WHERE id=?", (aid,))
            if r:
                ancestors.append(dict(r))
        target = None
        if task["target_id"]:
            r = self.db.one("SELECT id, name, address FROM targets WHERE id=?", (task["target_id"],))
            target = dict(r) if r else None

        # Relevant knowledge: this target's live observations, newest first.
        obs = self.knowledge.query(task["engagement_id"], target_id=task["target_id"], limit=100)
        observations = [
            {"id": o["id"], "kind": o["kind"], "statement": o["statement"], "status": o["status"]} for o in obs
        ]

        # This task's own recent executions, with bounded output excerpts.
        executions = []
        for r in self.db.all(
            "SELECT * FROM executions WHERE task_id=? ORDER BY created_at DESC LIMIT 5", (task["id"],)
        ):
            item = {
                "execution_id": r["id"],
                "argv": loads(r["argv"]),
                "status": r["status"],
                "exit_code": r["exit_code"],
                "error": r["error"],
            }
            if r["stdout_artifact"]:
                text = self.artifacts.read_text(r["stdout_artifact"])
                item["stdout_artifact"] = r["stdout_artifact"]
                item["stdout_excerpt"] = _number_lines(text, EXCERPT_CHARS)
                item["stdout_total_lines"] = text.count("\n") + 1
            executions.append(item)

        refs = []
        for ref in task["context_refs"]:
            if self.artifacts.exists(ref):
                text = self.artifacts.read_text(ref)
                refs.append({"artifact_id": ref, "excerpt": _number_lines(text, EXCERPT_CHARS)})

        bundle = {
            "task_id": task["id"],
            "objective": task["objective"],
            "task_type": task["type"],
            "target": target,
            "scope": scope,
            "ancestor_tasks": ancestors,
            "established_observations": observations,
            "recent_executions": executions,
            "relevant_evidence": refs,
            "params": task["params"],
            "remaining_budget": _remaining(task),
            **(extra or {}),
        }
        return self._fit(bundle)

    def _fit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        """Trim lowest-value sections until the bundle fits the token budget."""
        trimmed = []
        while estimate_tokens(bundle) > self.token_budget:
            if len(bundle["established_observations"]) > 10:
                bundle["established_observations"] = bundle["established_observations"][
                    : len(bundle["established_observations"]) // 2
                ]
                trimmed.append("observations")
            elif len(bundle["recent_executions"]) > 1:
                bundle["recent_executions"].pop()
                trimmed.append("executions")
            elif bundle["relevant_evidence"]:
                bundle["relevant_evidence"].pop()
                trimmed.append("evidence")
            else:
                for ex in bundle["recent_executions"]:
                    if len(ex.get("stdout_excerpt", "")) > 500:
                        ex["stdout_excerpt"] = ex["stdout_excerpt"][: len(ex["stdout_excerpt"]) // 2]
                        break
                else:
                    break
                trimmed.append("excerpt")
        if trimmed:
            bundle["context_trimmed"] = sorted(set(trimmed))
        return bundle


def _number_lines(text: str, max_chars: int) -> str:
    out, used = [], 0
    for i, line in enumerate(text.splitlines(), 1):
        entry = f"{i:5d}| {line}"
        if used + len(entry) > max_chars:
            out.append(f"... [truncated; retrieve more by line range]")
            break
        out.append(entry)
        used += len(entry) + 1
    return "\n".join(out)


def _remaining(task: dict[str, Any]) -> dict[str, int]:
    b, u = task["budget"], task["usage"]
    return {"invocations": b["max_invocations"] - u["invocations"], "executions": b["max_executions"] - u["executions"]}
