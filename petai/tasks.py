"""Task registry: persistent DAG with materialised ancestry paths.

The scheduler owns state, priority, resources and scope. Models never write
these fields; handlers only influence them through validated outcomes.
"""

from __future__ import annotations

import time
from typing import Any

from .db import Database, dumps, loads
from .models import TERMINAL, TRANSITIONS, TaskSpec, TaskState, Usage
from .policy import PolicyEngine, Scope

JSON_FIELDS = (
    "ancestor_ids",
    "dependencies",
    "budget",
    "usage",
    "params",
    "context_refs",
    "checkpoint",
    "pending_job",
    "result",
)


class InvalidTransition(Exception):
    pass


class TaskRegistry:
    def __init__(self, db: Database):
        self.db = db

    def create(self, engagement_id: str, spec: TaskSpec, *, parent_id: str | None = None) -> str:
        with self.db:
            parent, target_id = self._validate_submission(engagement_id, spec, parent_id)
            if spec.idempotency_key:
                row = self.db.one(
                    "SELECT id FROM tasks WHERE engagement_id=? AND idempotency_key=?",
                    (engagement_id, spec.idempotency_key),
                )
                if row:
                    self.db.event(
                        "task.duplicate",
                        {"existing": row["id"], "key": spec.idempotency_key},
                        task_id=row["id"],
                        engagement_id=engagement_id,
                    )
                    return row["id"]
            for dep in spec.dependencies:
                if not self.db.one("SELECT 1 FROM tasks WHERE id=? AND engagement_id=?", (dep, engagement_id)):
                    raise ValueError(f"unknown dependency {dep}")
            if parent_id:
                ancestors = parent["ancestor_ids"] + [parent_id]
                root_id, depth = parent["root_id"], parent["depth"] + 1
                target_id = spec.target_id or parent["target_id"]
            else:
                ancestors, root_id, depth, target_id = [], None, 0, spec.target_id
            task_id = self.db.next_id("TASK")
            now = time.time()
            deadline = now + spec.budget.deadline_s if spec.budget.deadline_s else None
            self.db.execute(
                "INSERT INTO tasks(id, engagement_id, target_id, parent_id, root_id, depth, ancestor_ids,"
                " type, objective, state, priority, dependencies, budget, usage, params,"
                " context_refs, checkpoint, pending_job, idempotency_key, deadline_at, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    engagement_id,
                    target_id,
                    parent_id,
                    root_id or task_id,
                    depth,
                    dumps(ancestors),
                    spec.type,
                    spec.objective,
                    TaskState.PENDING,
                    spec.priority,
                    dumps(spec.dependencies),
                    spec.budget.model_dump_json(),
                    Usage().model_dump_json(),
                    dumps(spec.params),
                    dumps(spec.context_refs),
                    dumps({}),
                    dumps({"kind": "step"}),
                    spec.idempotency_key,
                    deadline,
                    now,
                    now,
                ),
            )
            self.db.execute(
                "INSERT INTO nodes(id, type, engagement_id, metadata, created_at) VALUES (?,?,?,?,?)",
                (task_id, "task", engagement_id, dumps({"type": spec.type}), now),
            )
            if parent_id:
                self.db.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?)", (parent_id, task_id, "spawned", now))
            self.db.event(
                "task.created",
                {
                    "type": spec.type,
                    "parent": parent_id,
                    "priority": spec.priority,
                    "dependencies": spec.dependencies,
                    "target": target_id,
                },
                task_id=task_id,
                engagement_id=engagement_id,
            )
        return task_id

    def _validate_submission(self, engagement_id: str, spec: TaskSpec, parent_id: str | None):
        # Validate the trusted submission boundary, including handler children.
        parent = self.get(parent_id) if parent_id else None
        if parent and parent["engagement_id"] != engagement_id:
            message = "parent belongs to another engagement"
            raise ValueError(message)
        target_id = spec.target_id or (parent["target_id"] if parent else None)
        scope_row = self.db.one("SELECT scope_json FROM engagements WHERE id=?", (engagement_id,))
        if scope_row is None:
            raise KeyError(engagement_id)
        if target_id:
            target = self.db.one(
                "SELECT address FROM targets WHERE id=? AND engagement_id=?", (target_id, engagement_id)
            )
            if target is None or not PolicyEngine(Scope.model_validate_json(scope_row["scope_json"])).host_in_scope(
                target["address"]
            ):
                message = "target is missing, outside scope, or belongs to another engagement"
                raise ValueError(message)
        for ref in spec.context_refs:
            if not self.db.one("SELECT 1 FROM nodes WHERE id=? AND engagement_id=?", (ref, engagement_id)):
                message = f"context reference {ref} is missing or belongs to another engagement"
                raise ValueError(message)
        return parent, target_id

    def get(self, task_id: str) -> dict[str, Any]:
        row = self.db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        if row is None:
            raise KeyError(task_id)
        return _decode(row)

    def list(self, *, states: list[str] | None = None, engagement_id: str | None = None) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM tasks WHERE 1=1", []
        if states:
            q += f" AND state IN ({','.join('?' * len(states))})"
            args += states
        if engagement_id:
            q += " AND engagement_id=?"
            args.append(engagement_id)
        return [_decode(r) for r in self.db.all(q + " ORDER BY created_at", tuple(args))]

    def claim_ready(
        self,
        task_id: str,
        *,
        expected_updated_at: float,
        reason: str,
        lease_owner: str,
        lease_expires_at: float,
    ) -> bool:
        """Claim an unchanged READY task and journal the transition atomically."""
        with self.db:
            # BEGIN IMMEDIATE excludes competing writers until the claim commits.
            row = self.db.one(
                "SELECT state, updated_at, cancel_requested, deadline_at FROM tasks WHERE id=?",
                (task_id,),
            )
            if (
                row is None
                or row["state"] != TaskState.READY
                or row["updated_at"] != expected_updated_at
                or row["cancel_requested"]
                or (row["deadline_at"] is not None and time.time() > row["deadline_at"])
            ):
                return False
            self.transition(
                task_id,
                TaskState.RUNNING,
                reason=reason,
                lease_owner=lease_owner,
                lease_expires_at=lease_expires_at,
            )
            return True

    def transition(self, task_id: str, new: TaskState, *, reason: str = "", **fields: Any) -> None:
        with self.db:
            row = self.db.one("SELECT state, engagement_id FROM tasks WHERE id=?", (task_id,))
            old = TaskState(row["state"])
            if new != old and new not in TRANSITIONS.get(old, set()):
                raise InvalidTransition(f"{task_id}: {old} -> {new}")
            now = time.time()
            sets = {"state": new.value, "updated_at": now, **fields}
            if new == TaskState.READY:
                sets.setdefault("ready_since", now)
            if new in TERMINAL or new in (TaskState.READY, TaskState.WAITING):
                sets.setdefault("lease_owner", None)
                sets.setdefault("lease_expires_at", None)
            cols = ", ".join(f"{k}=?" for k in sets)
            vals = [dumps(v) if k in JSON_FIELDS and v is not None else v for k, v in sets.items()]
            self.db.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*vals, task_id))
            self.db.event(
                "task.state",
                {"from": old.value, "to": new.value, "reason": reason},
                task_id=task_id,
                engagement_id=row["engagement_id"],
            )

    def update(self, task_id: str, **fields: Any) -> None:
        sets = {**fields, "updated_at": time.time()}
        cols = ", ".join(f"{k}=?" for k in sets)
        vals = [dumps(v) if k in JSON_FIELDS and v is not None else v for k, v in sets.items()]
        self.db.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*vals, task_id))

    def children(self, task_id: str) -> list[dict[str, Any]]:
        return [_decode(r) for r in self.db.all("SELECT * FROM tasks WHERE parent_id=?", (task_id,))]

    def descendants(self, task_id: str) -> list[str]:
        # Materialised path makes this a single indexed-free scan; fine at MVP scale.
        return [
            r["id"]
            for r in self.db.all(
                "SELECT id FROM tasks WHERE EXISTS (SELECT 1 FROM json_each(tasks.ancestor_ids) WHERE value=?)",
                (task_id,),
            )
        ]

    def request_cancel(self, task_id: str, *, cascade: bool = True) -> list[str]:
        ids = [task_id] + (self.descendants(task_id) if cascade else [])
        with self.db:
            for tid in ids:
                self.db.execute(
                    "UPDATE tasks SET cancel_requested=1 WHERE id=? AND state NOT IN"
                    f" ({','.join('?' * len(TERMINAL))})",
                    (tid, *TERMINAL),
                )
            self.db.event("task.cancel_requested", {"ids": ids}, task_id=task_id)
        return ids


def _decode(row) -> dict[str, Any]:
    d = dict(row)
    for f in JSON_FIELDS:
        d[f] = loads(d[f])
    return d
