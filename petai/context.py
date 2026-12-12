"""Persist complete history centrally and pass bounded, relevant context to models."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from .artifacts import ArtifactStore
from .config import ContextConfig
from .db import Database
from .knowledge import KnowledgeBase
from .orm import Execution, Target, Task
from .secrets import SecretStore

_SHARED_KINDS = ("credential", "access", "route", "chain", "proof", "action")


class ContextResolver:
    def __init__(
        self,
        db: Database,
        artifacts: ArtifactStore,
        knowledge: KnowledgeBase,
        config: ContextConfig | None = None,
        secrets: SecretStore | None = None,
    ):
        self.db = db
        self.artifacts = artifacts
        self.knowledge = knowledge
        self.config = config or ContextConfig()
        self.secrets = secrets or SecretStore(None)

    def build(  # noqa: C901 - context assembly intentionally keeps related policy in one place.
        self, task: dict[str, Any], *, scope: dict[str, Any], extra: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        with self.db.read() as s:
            ancestors = []
            for aid in task["ancestor_ids"]:
                ancestor = s.get(Task, aid)
                if ancestor:
                    ancestors.append(
                        {
                            "id": ancestor.id,
                            "type": ancestor.type,
                            "objective": ancestor.objective,
                            "state": ancestor.state,
                        }
                    )
            target = None
            if task["target_id"]:
                found = s.get(Target, task["target_id"])
                target = {"id": found.id, "name": found.name, "address": found.address} if found else None
            stmt = select(Execution).where(Execution.task_id == task["id"]).order_by(Execution.created_at.desc())
            task_executions = list(s.scalars(stmt))

        obs = self.knowledge.query(task["engagement_id"], target_id=task["target_id"])
        observations = [
            {"id": o["id"], "kind": o["kind"], "statement": o["statement"], "status": o["status"], "data": o["data"]}
            for o in obs
        ]
        shared = self.knowledge.query(
            task["engagement_id"],
            kinds=_SHARED_KINDS,
            exclude_target_id=task["target_id"],
            statuses=("observed", "validated"),
        )[: self.config.max_shared_observations]
        shared_observations = [
            {
                "id": o["id"],
                "kind": o["kind"],
                "statement": o["statement"],
                "status": o["status"],
                "target_id": o["target_id"],
                "data": o["data"],
            }
            for o in shared
        ]

        remaining = self.config.max_total_output_chars
        supplied_artifact_ids = []
        executions = []
        for r in task_executions:
            item = {
                "execution_id": r.id,
                "argv": list(r.argv),
                "status": r.status,
                "exit_code": r.exit_code,
                "error": r.error,
            }
            for stream in ("stdout", "stderr"):
                artifact_id = getattr(r, f"{stream}_artifact")
                if not artifact_id:
                    continue
                supplied_artifact_ids.append(artifact_id)
                item[f"{stream}_artifact"] = artifact_id
                text = self.artifacts.read_text(artifact_id)
                excerpt, truncated, remaining = self._excerpt(text, artifact_id, remaining)
                if excerpt:
                    item[stream] = excerpt
                if truncated:
                    item[f"{stream}_truncated"] = True
            executions.append(item)

        refs = []
        for ref in task["context_refs"]:
            if not self.artifacts.exists(ref):
                continue
            supplied_artifact_ids.append(ref)
            text = self.artifacts.read_text(ref)
            content, truncated, remaining = self._excerpt(text, ref, remaining)
            ref_item = {"artifact_id": ref, "content": content}
            if truncated:
                ref_item["truncated"] = True
            refs.append(ref_item)

        return {
            "task_id": task["id"],
            "objective": task["objective"],
            "task_type": task["type"],
            "target": target,
            "scope": scope,
            "ancestor_tasks": ancestors,
            "established_observations": observations,
            "shared_observations": shared_observations,
            "recent_executions": executions,
            "relevant_evidence": refs,
            "supplied_artifact_ids": supplied_artifact_ids,
            "available_secrets": self.secrets.context_entries(),
            "params": task["params"],
            "remaining_budget": _remaining(task),
            **(extra or {}),
        }

    def _excerpt(self, text: str, artifact_id: str, remaining: int) -> tuple[str, bool, int]:
        limit = min(self.config.max_artifact_chars, max(0, remaining))
        if len(text) <= limit:
            return _number_lines(text), False, remaining - len(text)
        if limit == 0:
            return "", True, remaining
        excerpt = _numbered_excerpt(text, artifact_id, limit)
        return excerpt, True, max(0, remaining - limit)


def _numbered_excerpt(text: str, artifact_id: str, limit: int) -> str:
    lines = text.splitlines()
    head_budget = max(1, int(limit * 0.65))
    tail_budget = max(0, limit - head_budget)
    head, used = _take_lines(lines, head_budget)
    tail, tail_used = _take_lines(list(reversed(lines)), tail_budget)
    tail.reverse()
    numbered_head = [f"{i:5d}| {line}" for i, line in enumerate(head, 1)]
    tail_start = len(lines) - len(tail) + 1
    numbered_tail = [f"{i:5d}| {line}" for i, line in enumerate(tail, tail_start)]
    omitted = max(0, len(text) - used - tail_used)
    return "\n".join(
        [*numbered_head, f"[... {omitted} chars omitted; full output in {artifact_id} ...]", *numbered_tail]
    )


def _take_lines(lines: list[str], budget: int) -> tuple[list[str], int]:
    if budget <= 0 or not lines:
        return [], 0
    selected = []
    used = 0
    for line in lines:
        cost = len(line) + 1
        if selected and used + cost > budget:
            break
        selected.append(line[:budget])
        used += min(cost, budget)
        if used >= budget:
            break
    return selected, used


def _number_lines(text: str) -> str:
    return "\n".join(f"{i:5d}| {line}" for i, line in enumerate(text.splitlines(), 1))


def _remaining(task: dict[str, Any]) -> dict[str, int]:
    b, u = task["budget"], task["usage"]
    return {"invocations": b["max_invocations"] - u["invocations"], "executions": b["max_executions"] - u["executions"]}
