"""Crash reconciliation under the scheduler lock; never signal an unverified PID."""

import time

from .db import Database
from .executor import pid_alive
from .models import ExecJob, TaskState, parse_job
from .run_lock import SchedulerLocked
from .tasks import TaskRegistry


class LeaseHeld(SchedulerLocked):
    """RUNNING work is leased to another scheduler that may still be alive."""


class RecoveryService:
    def __init__(self, db: Database, tasks: TaskRegistry):
        self.db, self.tasks = db, tasks

    def live_leases(self, *, owner: str, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        return [
            t
            for t in self.tasks.list(states=[TaskState.RUNNING])
            if t["lease_owner"] not in (None, owner)
            and t["lease_expires_at"] is not None
            and t["lease_expires_at"] > now
        ]

    def ensure_no_live_leases(self, *, owner: str) -> None:
        """Refuse to reclaim work another scheduler renewed within its lease period.

        The workspace lock should make this impossible. If it happens, a second
        scheduler is running beyond the lock's reach (another host, a separate
        filesystem view), and recovering its tasks would run their jobs twice.
        """
        now = time.time()
        held = self.live_leases(owner=owner, now=now)
        if not held:
            return
        owners = sorted({t["lease_owner"] for t in held})
        remaining = max(t["lease_expires_at"] for t in held) - now
        message = (
            f"{len(held)} running task(s) are leased to {', '.join(owners)} for up to {remaining:.0f}s more;"
            " another scheduler may still be running. If it has stopped, wait for the leases to expire"
            " or run with --force-recover."
        )
        raise LeaseHeld(message)

    def recover(self) -> None:
        for task in self.tasks.list(states=[TaskState.RUNNING]):
            job = parse_job(task["pending_job"])
            if isinstance(job, ExecJob):
                ex = self.db.one(
                    "SELECT * FROM executions WHERE task_id=? AND status IN"
                    " ('requested','running') ORDER BY created_at DESC LIMIT 1",
                    (task["id"],),
                )
                if ex is not None:
                    alive = pid_alive(ex["pid"])
                    with self.db:
                        self.db.execute(
                            "UPDATE executions SET status='orphaned', error=? WHERE id=?",
                            (f"scheduler restart; unverified process alive={alive}", ex["id"]),
                        )
                    # Legacy execution records have no trustworthy process identity.
                    # A live PID might have been reused. Leave it alone and require
                    # reconciliation rather than risking a kill or duplicate work.
                    if alive or not job.idempotent:
                        self.tasks.transition(
                            task["id"],
                            TaskState.DEAD_LETTER,
                            reason=f"orphaned execution {ex['id']} requires reconciliation",
                        )
                        continue
            usage = task["usage"]
            usage["retries"] += 1
            self.tasks.transition(task["id"], TaskState.READY, reason="recovered after restart", usage=usage)
