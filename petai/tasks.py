"""Task registry: persistent DAG with materialised ancestry paths.

The scheduler owns state, priority, resources and scope. Models never write
these fields; handlers only influence them through validated outcomes.
"""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert

from .db import Database
from .engagements import EngagementArchived
from .models import TERMINAL, TRANSITIONS, TaskSpec, TaskState, Usage
from .orm import Edge, Engagement, Node, Target, Task
from .policy import PolicyEngine, Scope


class InvalidTransition(Exception):
    pass


class TaskRegistry:
    def __init__(self, db: Database):
        self.db = db

    def create(self, engagement_id: str, spec: TaskSpec, *, parent_id: str | None = None) -> str:
        with self.db:
            s = self.db.session
            parent, target_id = self._validate_submission(engagement_id, spec, parent_id)
            if spec.idempotency_key:
                existing = s.scalar(
                    select(Task.id).where(
                        Task.engagement_id == engagement_id, Task.idempotency_key == spec.idempotency_key
                    )
                )
                if existing:
                    self.db.event(
                        "task.duplicate",
                        {"existing": existing, "key": spec.idempotency_key},
                        task_id=existing,
                        engagement_id=engagement_id,
                    )
                    return existing
            for dep in spec.dependencies:
                if s.scalar(select(Task.id).where(Task.id == dep, Task.engagement_id == engagement_id)) is None:
                    raise ValueError(f"unknown dependency {dep}")
            if parent_id:
                ancestors = parent["ancestor_ids"] + [parent_id]
                root_id, depth = parent["root_id"], parent["depth"] + 1
                target_id = spec.target_id or parent["target_id"]
            else:
                ancestors, root_id, depth, target_id = [], None, 0, spec.target_id
            task_id = self.db.next_id("TASK")
            now = time.time()
            s.add(
                Task(
                    id=task_id,
                    engagement_id=engagement_id,
                    target_id=target_id,
                    parent_id=parent_id,
                    root_id=root_id or task_id,
                    depth=depth,
                    ancestor_ids=ancestors,
                    type=spec.type,
                    objective=spec.objective,
                    state=TaskState.PENDING.value,
                    priority=spec.priority,
                    dependencies=spec.dependencies,
                    budget=spec.budget.model_dump(),
                    usage=Usage().model_dump(),
                    params=spec.params,
                    context_refs=spec.context_refs,
                    checkpoint={},
                    pending_job={"kind": "step"},
                    idempotency_key=spec.idempotency_key,
                    deadline_at=now + spec.budget.deadline_s if spec.budget.deadline_s else None,
                    created_at=now,
                    updated_at=now,
                )
            )
            s.add(Node(id=task_id, type="task", engagement_id=engagement_id, meta={"type": spec.type}, created_at=now))
            if parent_id:
                s.execute(
                    insert(Edge)
                    .values(source_id=parent_id, destination_id=task_id, relationship="spawned", created_at=now)
                    .on_conflict_do_nothing()
                )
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
        s = self.db.session
        parent = self.get(parent_id) if parent_id else None
        if parent and parent["engagement_id"] != engagement_id:
            message = "parent belongs to another engagement"
            raise ValueError(message)
        target_id = spec.target_id or (parent["target_id"] if parent else None)
        engagement = s.get(Engagement, engagement_id)
        if engagement is None:
            raise KeyError(engagement_id)
        if engagement.archived_at is not None:
            raise EngagementArchived(engagement_id)
        if target_id:
            target = s.scalar(select(Target).where(Target.id == target_id, Target.engagement_id == engagement_id))
            if target is None or not PolicyEngine(Scope.model_validate_json(engagement.scope_json)).host_in_scope(
                target.address
            ):
                message = "target is missing, outside scope, or belongs to another engagement"
                raise ValueError(message)
        for ref in spec.context_refs:
            if s.scalar(select(Node.id).where(Node.id == ref, Node.engagement_id == engagement_id)) is None:
                message = f"context reference {ref} is missing or belongs to another engagement"
                raise ValueError(message)
        return parent, target_id

    def get(self, task_id: str) -> dict[str, Any]:
        with self.db.read() as s:
            task = s.get(Task, task_id)
            if task is None:
                raise KeyError(task_id)
            return task.to_dict()

    def list(self, *, states: list[str] | None = None, engagement_id: str | None = None) -> list[dict[str, Any]]:
        stmt = select(Task)
        if states:
            stmt = stmt.where(Task.state.in_(states))
        if engagement_id:
            stmt = stmt.where(Task.engagement_id == engagement_id)
        with self.db.read() as s:
            return [t.to_dict() for t in s.scalars(stmt.order_by(Task.created_at))]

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
            task = self.db.session.get(Task, task_id)
            if (
                task is None
                or task.state != TaskState.READY
                or task.updated_at != expected_updated_at
                or task.cancel_requested
                or (task.deadline_at is not None and time.time() > task.deadline_at)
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
            task = self._task(task_id)
            old = TaskState(task.state)
            if new != old and new not in TRANSITIONS.get(old, set()):
                raise InvalidTransition(f"{task_id}: {old} -> {new}")
            now = time.time()
            sets = {"state": new.value, "updated_at": now, **fields}
            if new == TaskState.READY:
                sets.setdefault("ready_since", now)
            if new in TERMINAL or new in (TaskState.READY, TaskState.WAITING):
                sets.setdefault("lease_owner", None)
                sets.setdefault("lease_expires_at", None)
            _assign(task, sets)
            self.db.event(
                "task.state",
                {"from": old.value, "to": new.value, "reason": reason},
                task_id=task_id,
                engagement_id=task.engagement_id,
            )

    def update(self, task_id: str, **fields: Any) -> None:
        with self.db:
            _assign(self._task(task_id), {**fields, "updated_at": time.time()})

    def expire_leases(self, owner: str, *, at: float) -> None:
        """Expire every RUNNING lease held by ``owner``."""
        with self.db:
            self.db.session.execute(
                update(Task)
                .where(Task.state == TaskState.RUNNING.value, Task.lease_owner == owner)
                .values(lease_expires_at=at)
            )

    def children(self, task_id: str) -> list[dict[str, Any]]:
        with self.db.read() as s:
            return [t.to_dict() for t in s.scalars(select(Task).where(Task.parent_id == task_id))]

    def descendants(self, task_id: str) -> list[str]:
        # The materialised path makes this a single scan; fine at MVP scale.
        with self.db.read() as s:
            return list(s.scalars(select(Task.id).where(_has_ancestor(task_id))))

    def request_cancel(self, task_id: str, *, cascade: bool = True) -> list[str]:
        ids = [task_id] + (self.descendants(task_id) if cascade else [])
        with self.db:
            self.db.session.execute(
                update(Task)
                .where(Task.id.in_(ids), Task.state.not_in([state.value for state in TERMINAL]))
                .values(cancel_requested=1)
            )
            self.db.event("task.cancel_requested", {"ids": ids}, task_id=task_id)
        return ids

    def _task(self, task_id: str) -> Task:
        task = self.db.session.get(Task, task_id)
        if task is None:
            raise KeyError(task_id)
        return task


def _assign(task: Task, values: dict[str, Any]) -> None:
    for column, value in values.items():
        setattr(task, Task.column_attribute(column), value.value if isinstance(value, TaskState) else value)


def _has_ancestor(task_id: str):
    """``task_id`` appears in the task's materialised ancestor path."""
    each = func.json_each(Task.ancestor_ids).table_valued("value")
    return select(each.c.value).where(each.c.value == task_id).exists()
