"""Durable human approval decisions and action matching."""

import time

from .db import Database, loads
from .models import ExecJob


class ApprovalService:
    def __init__(self, db: Database):
        self.db = db

    def request(self, task: dict, job: ExecJob, reason: str) -> str:
        with self.db:
            approval_id = self.db.next_id("APR")
            self.db.execute(
                "INSERT INTO approvals(id, task_id, engagement_id, action, reason, status, created_at)"
                " VALUES (?,?,?,?,?,'pending',?)",
                (approval_id, task["id"], task["engagement_id"], job.model_dump_json(), reason, time.time()),
            )
            self.db.event(
                "approval.requested",
                {"id": approval_id, "argv": job.argv, "reason": reason},
                task_id=task["id"],
                engagement_id=task["engagement_id"],
            )
        return approval_id

    def matches(self, task: dict, job: ExecJob) -> bool:
        row = self.db.one("SELECT * FROM approvals WHERE id=?", (job.approval_id,))
        if not row or row["status"] != "approved":
            return False
        if row["task_id"] != task["id"] or row["engagement_id"] != task["engagement_id"]:
            return False
        if self.db.one(
            "SELECT 1 FROM events WHERE kind='exec.authorized' AND task_id=? AND json_extract(data, '$.approval_id')=?",
            (task["id"], job.approval_id),
        ):
            return False
        expected = job.model_dump(exclude={"approval_id"})
        action = loads(row["action"])
        action.pop("approval_id", None)
        return action == expected

    def decide_approval(self, approval_id: str, approved: bool, actor: str) -> None:
        with self.db:
            row = self.db.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
            if row is None or row["status"] != "pending":
                message = f"{approval_id} is not pending"
                raise ValueError(message)
            status = "approved" if approved else "denied"
            self.db.execute(
                "UPDATE approvals SET status=?, decided_by=?, decided_at=? WHERE id=?",
                (status, actor, time.time(), approval_id),
            )
            self.db.event(
                "approval.decided",
                {"id": approval_id, "status": status, "actor": actor},
                task_id=row["task_id"],
                engagement_id=row["engagement_id"],
            )
