"""Context engine: builds a persisted context bundle per invocation.

Store the entire history centrally; pass only relevant history into each
invocation; preserve exactly what was passed for reproducibility.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from .artifacts import ArtifactStore
from .db import Database
from .knowledge import KnowledgeBase
from .orm import Execution, Target, Task
from .secrets import SecretStore


class ContextResolver:
    def __init__(
        self,
        db: Database,
        artifacts: ArtifactStore,
        knowledge: KnowledgeBase,
        secrets: SecretStore | None = None,
    ):
        self.db = db
        self.artifacts = artifacts
        self.knowledge = knowledge
        self.secrets = secrets or SecretStore(None)

    def build(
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

        # Relevant knowledge: this target's live observations, newest first.
        obs = self.knowledge.query(task["engagement_id"], target_id=task["target_id"])
        observations = [
            {"id": o["id"], "kind": o["kind"], "statement": o["statement"], "status": o["status"]} for o in obs
        ]

        # This task's executions, newest first, with full numbered output.
        executions = []
        for r in task_executions:
            item = {
                "execution_id": r.id,
                "argv": list(r.argv),
                "status": r.status,
                "exit_code": r.exit_code,
                "error": r.error,
            }
            if r.stdout_artifact:
                text = self.artifacts.read_text(r.stdout_artifact)
                item["stdout_artifact"] = r.stdout_artifact
                item["stdout"] = _number_lines(text)
            executions.append(item)

        refs = []
        for ref in task["context_refs"]:
            if self.artifacts.exists(ref):
                text = self.artifacts.read_text(ref)
                refs.append({"artifact_id": ref, "content": _number_lines(text)})

        return {
            "task_id": task["id"],
            "objective": task["objective"],
            "task_type": task["type"],
            "target": target,
            "scope": scope,
            "ancestor_tasks": ancestors,
            "established_observations": observations,
            "recent_executions": executions,
            "relevant_evidence": refs,
            "available_secrets": self.secrets.context_entries(),
            "params": task["params"],
            "remaining_budget": _remaining(task),
            **(extra or {}),
        }


def _number_lines(text: str) -> str:
    return "\n".join(f"{i:5d}| {line}" for i, line in enumerate(text.splitlines(), 1))


def _remaining(task: dict[str, Any]) -> dict[str, int]:
    b, u = task["budget"], task["usage"]
    return {"invocations": b["max_invocations"] - u["invocations"], "executions": b["max_executions"] - u["executions"]}
