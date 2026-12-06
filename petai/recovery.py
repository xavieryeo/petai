"""Crash reconciliation under the scheduler lock; never signal an unverified PID."""

from .db import Database
from .executor import pid_alive
from .models import ExecJob, TaskState, parse_job
from .tasks import TaskRegistry


class RecoveryService:
    def __init__(self, db: Database, tasks: TaskRegistry):
        self.db, self.tasks = db, tasks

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
