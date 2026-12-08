"""Durable human approval decisions and action matching."""

import time
from typing import Any

from sqlalchemy import func, select

from .db import Database
from .models import ExecJob
from .orm import Approval, Event


class ApprovalService:
    def __init__(self, db: Database):
        self.db = db

    def request(self, task: dict, job: ExecJob, reason: str) -> str:
        with self.db:
            approval_id = self.db.next_id("APR")
            self.db.session.add(
                Approval(
                    id=approval_id,
                    task_id=task["id"],
                    engagement_id=task["engagement_id"],
                    action=job.model_dump(mode="json"),
                    reason=reason,
                    status="pending",
                    created_at=time.time(),
                )
            )
            self.db.event(
                "approval.requested",
                {"id": approval_id, "argv": job.argv, "reason": reason},
                task_id=task["id"],
                engagement_id=task["engagement_id"],
            )
        return approval_id

    def get(self, approval_id: str) -> dict[str, Any] | None:
        with self.db.read() as s:
            approval = s.get(Approval, approval_id)
            return approval.to_dict() if approval else None

    def pending(self) -> list[dict[str, Any]]:
        with self.db.read() as s:
            stmt = select(Approval).where(Approval.status == "pending").order_by(Approval.created_at)
            return [a.to_dict() for a in s.scalars(stmt)]

    def pending_count(self) -> int:
        with self.db.read() as s:
            return s.scalar(select(func.count()).select_from(Approval).where(Approval.status == "pending")) or 0

    def matches(self, task: dict, job: ExecJob) -> bool:
        with self.db.read() as s:
            approval = s.get(Approval, job.approval_id)
            if not approval or approval.status != "approved":
                return False
            if approval.task_id != task["id"] or approval.engagement_id != task["engagement_id"]:
                return False
            consumed = s.scalar(
                select(Event.seq).where(
                    Event.kind == "exec.authorized",
                    Event.task_id == task["id"],
                    func.json_extract(Event.data, "$.approval_id") == job.approval_id,
                )
            )
            if consumed is not None:
                return False
            action = dict(approval.action)
        action.pop("approval_id", None)
        return action == job.model_dump(exclude={"approval_id"})

    def decide_approval(self, approval_id: str, approved: bool, actor: str) -> None:
        with self.db:
            approval = self.db.session.get(Approval, approval_id)
            if approval is None or approval.status != "pending":
                message = f"{approval_id} is not pending"
                raise ValueError(message)
            approval.status = "approved" if approved else "denied"
            approval.decided_by = actor
            approval.decided_at = time.time()
            self.db.event(
                "approval.decided",
                {"id": approval_id, "status": approval.status, "actor": actor},
                task_id=approval.task_id,
                engagement_id=approval.engagement_id,
            )
