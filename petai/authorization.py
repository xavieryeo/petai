"""Validate queued execution against the task and the engagement's current scope."""

import time
from dataclasses import dataclass

from .db import Database, loads
from .engagements import EngagementService
from .models import ExecJob, TaskState
from .policy import Decision
from .secrets import SecretStore
from .tasks import TaskRegistry


class AuthorizationDenied(ValueError):
    pass


@dataclass(frozen=True)
class AuthorizedExecution:
    task_id: str
    engagement_id: str
    target_id: str | None
    action: str  # immutable snapshot; revalidated by Executor immediately before spawn

    @property
    def job(self) -> ExecJob:
        return ExecJob.model_validate_json(self.action)


class ExecutionAuthorization:
    def __init__(
        self,
        db: Database,
        tasks: TaskRegistry,
        engagements: EngagementService,
        secrets: SecretStore | None = None,
    ):
        self.db = db
        self.tasks = tasks
        self.engagements = engagements
        self.secrets = secrets or SecretStore(None)

    def check(self, task: dict, job: ExecJob) -> Decision:
        address = None
        if task["target_id"]:
            target = self.engagements.target(task["target_id"])
            if target is None or target["engagement_id"] != task["engagement_id"]:
                return Decision(allowed=False, reason="target does not belong to the engagement")
            address = target["address"]
        policy = self.engagements.policy(task["engagement_id"])
        decision = policy.check_exec(job.argv, target_address=address)
        if not decision.allowed:
            return decision
        # Scope first, then secret references: a host-bound credential may only
        # appear in a command confined to its hosts. Read live, so a credential
        # added mid-engagement is usable on the next attempt.
        return self.secrets.check(job.argv, policy)

    def authorize(self, task_id: str, job: ExecJob) -> AuthorizedExecution:
        task = self.tasks.get(task_id)
        if task["state"] != TaskState.RUNNING or task["cancel_requested"]:
            message = "execution requires a running, uncancelled task"
            raise AuthorizationDenied(message)
        if task["deadline_at"] and time.time() >= task["deadline_at"]:
            message = "task deadline exceeded"
            raise AuthorizationDenied(message)
        if task["usage"]["executions"] >= task["budget"]["max_executions"]:
            message = "execution budget exhausted"
            raise AuthorizationDenied(message)
        if task["pending_job"] != job.model_dump():
            message = "execution does not match the admitted job"
            raise AuthorizationDenied(message)
        decision = self.check(task, job)
        if not decision.allowed:
            raise AuthorizationDenied(decision.reason)
        return AuthorizedExecution(task_id, task["engagement_id"], task["target_id"], job.model_dump_json())

    def revalidate(self, request: AuthorizedExecution) -> None:
        current = self.authorize(request.task_id, request.job)
        if (current.engagement_id, current.target_id, loads(current.action)) != (
            request.engagement_id,
            request.target_id,
            loads(request.action),
        ):
            message = "execution authorization no longer matches the task"
            raise AuthorizationDenied(message)

    def consume(self, request: AuthorizedExecution) -> None:
        """Called in the execution-record transaction, once per process request."""
        self.revalidate(request)
        self.db.event(
            "exec.authorized",
            {"argv": request.job.argv},
            task_id=request.task_id,
            engagement_id=request.engagement_id,
        )
