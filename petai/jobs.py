"""Run jobs and apply their outcomes through one task-state coordinator."""

import asyncio
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from .approvals import ApprovalService
from .authorization import AuthorizationDenied, ExecutionAuthorization
from .db import Database
from .executor import Executor
from .handlers import Done, Fail, Wait
from .handlers.runner import HandlerRunner
from .models import ExecJob, ReasonJob, StepJob, TaskState
from .provider_state import ProviderStateStore
from .reasoning import ReasoningRunner
from .router import Route
from .tasks import TaskRegistry


class JobDispatcher:
    def __init__(
        self,
        *,
        db: Database,
        tasks: TaskRegistry,
        handlers: HandlerRunner,
        reasoning: ReasoningRunner,
        executor: Executor,
        authorization: ExecutionAuthorization,
        approvals: ApprovalService,
        provider_state: ProviderStateStore,
    ):
        self.db, self.tasks = db, tasks
        self.handlers, self.reasoning, self.executor = handlers, reasoning, executor
        self.authorization, self.approvals, self.provider_state = authorization, approvals, provider_state

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[None]:
        async with self.reasoning.session():
            try:
                yield
            finally:
                await self.executor.aclose()

    async def run(self, task_id: str, job: StepJob | ExecJob | ReasonJob, route: Route | None) -> None:
        if isinstance(job, StepJob):
            await self._guard(task_id, self._step(task_id))
        elif isinstance(job, ExecJob):
            await self._guard(task_id, self._exec(task_id, job))
        else:
            if route is None:
                message = "reasoning dispatch requires an admitted route"
                raise ValueError(message)
            await self._guard(task_id, self._reason(task_id, job, route))

    async def _guard(self, task_id: str, coro) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            t = self.tasks.get(task_id)
            if t["state"] == TaskState.RUNNING:
                reason = "deadline exceeded" if t["deadline_at"] and time.time() > t["deadline_at"] else "cancelled"
                new = TaskState.FAILED if reason.startswith("deadline") else TaskState.CANCELLED
                self.tasks.transition(task_id, new, reason=reason, error=reason if new == TaskState.FAILED else None)
        except Exception as exc:  # noqa: BLE001 - infrastructure failure, never crash the loop
            error = f"{type(exc).__name__}: {exc}"
            if self.tasks.get(task_id)["state"] == TaskState.RUNNING:
                self._retry_or(task_id, TaskState.DEAD_LETTER, error, job={"kind": "step"})
            else:
                self.db.event("task.error_after_transition", {"error": error}, task_id=task_id)

    def _retry_or(self, task_id: str, terminal: TaskState, error: str, *, job: dict) -> None:
        t = self.tasks.get(task_id)
        usage = t["usage"]
        usage["retries"] += 1
        if usage["retries"] > t["budget"]["max_retries"]:
            self.tasks.transition(task_id, terminal, reason=f"retries exhausted: {error}", error=error, usage=usage)
        else:
            self.tasks.transition(task_id, TaskState.READY, reason=f"retry: {error}", usage=usage, pending_job=job)

    async def _step(self, task_id: str) -> None:
        t = self.tasks.get(task_id)
        result = await self.handlers.run(t)
        if result is None:
            self.tasks.transition(
                task_id,
                TaskState.DEAD_LETTER,
                reason=f"no handler for {t['type']}",
                error=f"no handler for {t['type']}",
            )
            return
        usage = t["usage"]
        usage["steps"] += 1
        self._apply(t, result.checkpoint, result.outcome, usage)

    def _apply(self, t: dict[str, Any], cp: dict, outcome: Any, usage: dict) -> None:
        tid, tasks = t["id"], self.tasks
        if isinstance(outcome, Done):
            tasks.transition(
                tid,
                TaskState.COMPLETED,
                reason="handler done",
                result=outcome.result,
                checkpoint=cp,
                usage=usage,
                pending_job=None,
            )
        elif isinstance(outcome, Fail):
            tasks.transition(
                tid, TaskState.FAILED, reason=outcome.error, error=outcome.error, checkpoint=cp, usage=usage
            )
        elif isinstance(outcome, Wait):
            if not outcome.children:
                cp["last"] = {"kind": "children", "results": {}}
                tasks.transition(
                    tid, TaskState.READY, reason="no children", checkpoint=cp, usage=usage, pending_job={"kind": "step"}
                )
            else:
                cp["waiting_on"] = outcome.children
                tasks.transition(
                    tid,
                    TaskState.WAITING,
                    reason=f"waiting on {len(outcome.children)} children",
                    checkpoint=cp,
                    usage=usage,
                )
        elif isinstance(outcome, ReasonJob):
            if usage["invocations"] >= t["budget"]["max_invocations"]:
                tasks.transition(
                    tid, TaskState.EXHAUSTED, reason="invocation budget exhausted", checkpoint=cp, usage=usage
                )
            else:
                tasks.transition(
                    tid,
                    TaskState.READY,
                    reason="needs reasoning",
                    checkpoint=cp,
                    usage=usage,
                    pending_job=outcome.model_dump(),
                )
        elif isinstance(outcome, ExecJob):
            self._apply_exec(t, cp, outcome, usage)
        else:
            message = f"handler returned {outcome!r}"
            raise TypeError(message)

    def _apply_exec(self, t: dict[str, Any], cp: dict, job: ExecJob, usage: dict) -> None:
        tid, tasks = t["id"], self.tasks
        if usage["executions"] >= t["budget"]["max_executions"]:
            tasks.transition(tid, TaskState.EXHAUSTED, reason="execution budget exhausted", checkpoint=cp, usage=usage)
            return
        decision = self.authorization.check(t, job)
        if not decision.allowed:
            ex_id = self.executor.record_denied(
                task_id=tid,
                engagement_id=t["engagement_id"],
                target_id=t["target_id"],
                argv=job.argv,
                purpose=job.purpose,
                reason=decision.reason,
            )
            cp["last"] = {"kind": "exec", "execution_id": ex_id, "denied": decision.reason}
            tasks.transition(
                tid,
                TaskState.READY,
                reason=f"policy denied: {decision.reason}",
                checkpoint=cp,
                usage=usage,
                pending_job={"kind": "step"},
            )
            return
        if decision.needs_approval:
            ap_id = self.approvals.request(t, job, decision.reason)
            cp["awaiting_approval"] = ap_id
            tasks.transition(tid, TaskState.WAITING, reason=f"awaiting approval {ap_id}", checkpoint=cp, usage=usage)
            return
        tasks.transition(
            tid, TaskState.READY, reason="needs execution", checkpoint=cp, usage=usage, pending_job=job.model_dump()
        )

    async def _exec(self, task_id: str, job: ExecJob) -> None:
        t = self.tasks.get(task_id)
        try:
            request = self.authorization.authorize(task_id, job)
            res = await self.executor.run(request)
        except AuthorizationDenied as exc:
            ex_id = self.executor.record_denied(
                task_id=task_id,
                engagement_id=t["engagement_id"],
                target_id=t["target_id"],
                argv=job.argv,
                purpose=job.purpose,
                reason=str(exc),
            )
            cp = t["checkpoint"]
            cp["last"] = {"kind": "exec", "execution_id": ex_id, "denied": str(exc)}
            self.tasks.transition(
                task_id,
                TaskState.READY,
                reason=f"policy denied: {exc}",
                checkpoint=cp,
                pending_job={"kind": "step"},
            )
            return
        t = self.tasks.get(task_id)
        usage, cp = t["usage"], t["checkpoint"]
        usage["executions"] += 1
        cp["last"] = {
            "kind": "exec",
            "execution_id": res.execution_id,
            "status": res.status,
            "exit_code": res.exit_code,
            "stdout_artifact": res.stdout_artifact,
            "stderr_artifact": res.stderr_artifact,
            "error": res.error,
        }
        self.tasks.transition(
            task_id,
            TaskState.READY,
            reason=f"execution {res.status}",
            checkpoint=cp,
            usage=usage,
            pending_job={"kind": "step"},
        )

    async def _reason(self, task_id: str, job: ReasonJob, route: Route) -> None:
        result = await self.reasoning.run(self.tasks.get(task_id), job, route)
        inv_id, resp_art, resp, error = result.invocation_id, result.response_artifact, result.response, result.error
        t = self.tasks.get(task_id)
        usage, cp = t["usage"], t["checkpoint"]
        if error is not None:
            self.provider_state.record_failure(route.provider, error.kind, error.retry_after_s)
            if error.kind in ("quota_exhausted", "auth"):
                # Not the task's fault: requeue without charging its retry budget.
                self.tasks.transition(
                    task_id,
                    TaskState.READY,
                    reason=f"provider {route.provider}: {error.kind}",
                    pending_job=job.model_dump(),
                )
            else:
                self._retry_or(task_id, TaskState.FAILED, str(error), job=job.model_dump())
            return
        usage["invocations"] += 1
        cp["session_id"] = resp.session_id
        structured, problem = result.structured, result.problem
        if problem:
            # Bounded correction: ask again with the validation error, charged to retries.
            usage["retries"] += 1
            if usage["retries"] > t["budget"]["max_retries"] or usage["invocations"] >= t["budget"]["max_invocations"]:
                self.tasks.transition(
                    task_id,
                    TaskState.FAILED,
                    reason=f"malformed response: {problem}",
                    error=problem,
                    usage=usage,
                    checkpoint=cp,
                )
            else:
                retry = job.model_copy(deep=True)
                retry.extra_context["previous_response_invalid"] = problem
                self.tasks.transition(
                    task_id,
                    TaskState.READY,
                    reason=f"malformed response: {problem}",
                    usage=usage,
                    checkpoint=cp,
                    pending_job=retry.model_dump(),
                )
            return
        cp["last"] = {
            "kind": "reason",
            "invocation_id": inv_id,
            "response_artifact": resp_art,
            "provider": route.provider,
            "model": route.model,
            "text": resp.text,
            "structured": structured,
        }
        self.tasks.transition(
            task_id,
            TaskState.READY,
            reason=f"invocation {inv_id} ok",
            usage=usage,
            checkpoint=cp,
            pending_job={"kind": "step"},
        )
