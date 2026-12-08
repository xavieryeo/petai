"""One-run scheduler: readiness, fair selection, admission, and dispatch lifecycle."""

import asyncio
import os
import sqlite3
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from .config import SchedulerConfig
from .db import Database
from .governor import Grant, ResourceGovernor
from .jobs import JobDispatcher
from .models import TERMINAL, ExecJob, ReasonJob, StepJob, TaskState, parse_job
from .orm import Approval, ProviderState, Target, Task
from .recovery import RecoveryService
from .router import ModelRouter, Route
from .run_lock import SchedulerLocked, WorkspaceLease, WorkspaceMoved, workspace_lock
from .tasks import TaskRegistry

FAILED_DEP_STATES = {
    TaskState.FAILED,
    TaskState.BLOCKED,
    TaskState.CANCELLED,
    TaskState.EXHAUSTED,
    TaskState.DEAD_LETTER,
}


@dataclass
class Plan:
    task: dict[str, Any]
    job: Any
    route: Route | None
    effective_priority: float


class Scheduler:
    """Single-use. All work and adapter activation happen under the workspace lock."""

    def __init__(
        self,
        *,
        config: SchedulerConfig,
        workspace_path: Path,
        db: Database,
        tasks: TaskRegistry,
        governor: ResourceGovernor,
        router: ModelRouter,
        jobs: JobDispatcher,
        recovery: RecoveryService,
    ):
        self.cfg, self.workspace_path, self.db, self.tasks = config, workspace_path, db, tasks
        self.governor, self.router, self.jobs, self.recovery = governor, router, jobs, recovery
        self.worker_id = f"sched-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.running: dict[str, asyncio.Task] = {}
        self.wake: asyncio.Event | None = None
        self.wrr_current: dict[str, float] = {}
        self._started = False
        self._worker_errors: list[BaseException] = []
        self._lease: WorkspaceLease | None = None

    async def run(
        self,
        *,
        until_idle: bool = True,
        max_seconds: float | None = None,
        max_provider_wait_s: float = 600,
        force_recover: bool = False,
    ) -> dict[str, Any]:
        """Run under the workspace lock.

        ``force_recover`` reclaims RUNNING tasks whose leases another scheduler
        has not let expire. Use it only after confirming that scheduler stopped.
        """
        if self._started:
            message = "Scheduler instances are single-use; build a new scheduler for each run"
            raise RuntimeError(message)
        self._started = True
        self.wake = asyncio.Event()
        with workspace_lock(self.workspace_path) as lease:
            self._lease = lease
            if force_recover:
                with self.db:
                    self.db.event("scheduler.force_recover", {"worker": self.worker_id})
            else:
                # Second line of defence if the lock is ever bypassed: never
                # reclaim work another scheduler may still be running.
                self.recovery.ensure_no_live_leases(owner=self.worker_id)
            self.recovery.recover()
            async with self.jobs.session():
                try:
                    await self._loop(until_idle, max_seconds, max_provider_wait_s)
                finally:
                    running = list(self.running.values())
                    for task in running:
                        if not task.cancelling():
                            task.cancel()
                    await asyncio.gather(*running, return_exceptions=True)
                    self._expire_own_leases()
        return self.summary()

    def _expire_own_leases(self) -> None:
        """After a clean exit, leftover RUNNING tasks are recoverable at once."""
        with suppress(sqlite3.Error, SQLAlchemyError):
            self.tasks.expire_leases(self.worker_id, at=time.time())

    async def _loop(self, until_idle: bool, max_seconds: float | None, max_provider_wait_s: float) -> None:
        started = time.monotonic()
        while True:
            if self._worker_errors:
                raise self._worker_errors[0]
            self.promote()
            dispatched = 0
            while (plan := self.select()) is not None:
                if self.dispatch(plan):
                    dispatched += 1
                else:
                    # Refresh readiness after a stale, cancelled or expired selection.
                    self.promote()
            if until_idle and not self.running and not dispatched and not self._worth_waiting(max_provider_wait_s):
                break
            if max_seconds is not None and time.monotonic() - started > max_seconds:
                break
            self.wake.clear()
            with suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), timeout=self.cfg.tick_s)
            self.heartbeat()

    def summary(self) -> dict[str, Any]:
        with self.db.read() as s:
            states = dict(s.execute(select(Task.state, func.count()).group_by(Task.state)).all())
            pending = s.scalar(select(func.count()).select_from(Approval).where(Approval.status == "pending"))
        return {"states": states, "pending_approvals": pending}

    def _worth_waiting(self, horizon: float) -> bool:
        """Keep running if READY work is only held back by a provider pause that ends soon."""
        if not self.tasks.list(states=[TaskState.READY]):
            return False
        now = time.time()
        with self.db.read() as s:
            until = s.scalar(
                select(ProviderState.paused_until).where(
                    ProviderState.provider == self.router.provider, ProviderState.paused_until > now
                )
            )
        return bool(until and until - now <= horizon)

    def heartbeat(self) -> None:
        # Fail closed: cancel running work rather than continue on another directory.
        if self._lease is not None:
            self._lease.check()
        expires = time.time() + self.cfg.lease_s
        for tid in self.running:
            self.tasks.update(tid, lease_expires_at=expires)

    def _cancel_running(self, task_id: str) -> None:
        worker = self.running[task_id]
        if not worker.cancelling():
            worker.cancel()

    # -- promotion: dependency resolution, children, approvals, cancellation ---
    def promote(self) -> None:
        tasks = self.tasks
        now = time.time()
        for t in tasks.list(states=[TaskState.PENDING, TaskState.READY, TaskState.WAITING, TaskState.RUNNING]):
            state = TaskState(t["state"])
            if self._stop_requested(t, state, now):
                continue
            if state == TaskState.PENDING:
                deps = [tasks.get(d) for d in t["dependencies"]]
                if any(TaskState(d["state"]) in FAILED_DEP_STATES for d in deps):
                    tasks.transition(t["id"], TaskState.BLOCKED, reason="dependency failed")
                elif all(d["state"] == TaskState.COMPLETED for d in deps):
                    tasks.transition(t["id"], TaskState.READY, reason="dependencies satisfied")
            elif state == TaskState.WAITING:
                self._promote_waiting(t)

    def _stop_requested(self, t: dict, state: TaskState, now: float) -> bool:
        if t["cancel_requested"]:
            if state == TaskState.RUNNING and t["id"] in self.running:
                self._cancel_running(t["id"])
            elif state != TaskState.RUNNING:
                self.tasks.transition(t["id"], TaskState.CANCELLED, reason="cancel requested")
            return True
        if t["deadline_at"] is not None and now > t["deadline_at"]:
            if t["id"] in self.running:
                self._cancel_running(t["id"])
            if state != TaskState.RUNNING:
                self.tasks.transition(t["id"], TaskState.FAILED, reason="deadline exceeded", error="deadline exceeded")
            return True
        return False

    def _promote_waiting(self, t: dict[str, Any]) -> None:
        cp = t["checkpoint"]
        if "waiting_on" in cp:
            kids = [self.tasks.get(c) for c in cp["waiting_on"]]
            if all(TaskState(k["state"]) in TERMINAL for k in kids):
                cp.pop("waiting_on")
                cp["last"] = {
                    "kind": "children",
                    "results": {
                        k["id"]: {"state": k["state"], "result": k["result"], "error": k["error"]} for k in kids
                    },
                }
                self.tasks.transition(
                    t["id"], TaskState.READY, reason="children finished", checkpoint=cp, pending_job={"kind": "step"}
                )
        elif "awaiting_approval" in cp:
            with self.db.read() as s:
                ap = s.get(Approval, cp["awaiting_approval"]).to_dict()
            if ap["status"] == "pending":
                return
            cp.pop("awaiting_approval")
            if ap["status"] == "approved":
                job = ap["action"] | {"approval_id": ap["id"]}
                self.tasks.transition(
                    t["id"], TaskState.READY, reason=f"approval {ap['id']} granted", checkpoint=cp, pending_job=job
                )
            else:
                cp["last"] = {"kind": "exec", "denied": f"human denied approval {ap['id']}"}
                self.tasks.transition(
                    t["id"],
                    TaskState.READY,
                    reason=f"approval {ap['id']} denied",
                    checkpoint=cp,
                    pending_job={"kind": "step"},
                )

    # -- selection ------------------------------------------------------------
    def select(self) -> Plan | None:
        now = time.time()
        aging = self.cfg.aging_per_minute / 60.0
        groups: dict[str, list[Plan]] = {}
        weights: dict[str, int] = {}
        for t in self.tasks.list(states=[TaskState.READY]):
            if t["cancel_requested"] or t["id"] in self.running:
                continue
            plan = self._plan(t, now, aging)
            if plan is None:
                continue
            key = t["target_id"] or "_engagement"
            groups.setdefault(key, []).append(plan)
            if key not in weights:
                weights[key] = self._target_weight(t["target_id"])
        if not groups:
            return None
        held = self._admit_targets(groups, weights)
        if not groups:
            return None
        # Smooth weighted round robin across targets (deterministic, starvation-free).
        # Like deficit round robin, a group with no eligible work forfeits stale credit.
        for key in list(self.wrr_current):
            if key not in groups:
                del self.wrr_current[key]
        total = sum(weights.values())
        for key, w in weights.items():
            self.wrr_current[key] = self.wrr_current.get(key, 0) + w
        chosen = max(groups, key=lambda k: (self.wrr_current[k], k))
        self.wrr_current[chosen] -= total
        best = max(groups[chosen], key=lambda p: (p.effective_priority, -p.task["created_at"]))
        self.db.event(
            "scheduler.decision",
            {
                "job": best.job.kind,
                "target_group": chosen,
                "base_priority": best.task["priority"],
                "effective_priority": round(best.effective_priority, 2),
                "waited_s": round(now - (best.task["ready_since"] or now), 2),
                "competing_targets": sorted(groups),
                "held_targets": sorted(held),
                "candidates_in_target": len(groups[chosen]),
                "route": best.route
                and {
                    "provider": best.route.provider,
                    "model": best.route.model,
                    "effort": best.route.effort,
                },
                "slots": self.governor.snapshot(),
            },
            task_id=best.task["id"],
            engagement_id=best.task["engagement_id"],
        )
        return best

    def _admit_targets(self, groups: dict[str, list[Plan]], weights: dict[str, int]) -> list[str]:
        """Bound how many targets are worked at once. Mutates groups/weights in place to
        drop tasks for targets beyond the cap; returns the target keys held back.

        Targets with work already running or waiting stay admitted. Remaining capacity
        goes to the oldest ready-but-not-yet-started targets, giving a stable working set
        that drains before a new target is opened. Target-less engagement work (reports)
        is never gated.
        """
        cap = self.governor.concurrency.active_targets
        if not cap:
            return []
        in_progress = {
            t["target_id"] for t in self.tasks.list(states=[TaskState.RUNNING, TaskState.WAITING]) if t["target_id"]
        }
        budget = max(0, cap - len(in_progress))
        ready_new = sorted(
            (k for k in groups if k != "_engagement" and k not in in_progress), key=self._target_created_at
        )
        admitted = in_progress | set(ready_new[:budget]) | {"_engagement"}
        held = [k for k in groups if k not in admitted]
        for k in held:
            del groups[k]
            weights.pop(k, None)
            self.wrr_current.pop(k, None)
        return held

    def _target_created_at(self, target_id: str) -> float:
        with self.db.read() as s:
            created = s.scalar(select(Target.created_at).where(Target.id == target_id))
        return created if created is not None else 0.0

    def _target_weight(self, target_id: str | None) -> int:
        if not target_id:
            return 1
        with self.db.read() as s:
            weight = s.scalar(select(Target.weight).where(Target.id == target_id))
        return weight if weight is not None else 1

    def _plan(self, t: dict[str, Any], now: float, aging: float) -> Plan | None:
        job = parse_job(t["pending_job"]) or StepJob()
        eff = t["priority"] + aging * (now - (t["ready_since"] or now))
        if isinstance(job, StepJob):
            return Plan(t, job, None, eff)
        if isinstance(job, ExecJob):
            ok, _ = self.governor.can_exec(t["target_id"], _service_key(t))
            return Plan(t, job, None, eff) if ok else None
        for route in self.router.candidates():
            ok, _ = self.governor.can_reason(t["target_id"], route.provider)
            if ok:
                return Plan(t, job, route, eff)
        return None

    def dispatch(self, plan: Plan) -> bool:
        t, gov = plan.task, self.governor
        if isinstance(plan.job, ReasonJob):
            if plan.route is None:
                message = "reasoning admission requires a route"
                raise ValueError(message)
            grant = gov.acquire_reasoning(t["target_id"], plan.route.provider)
        elif isinstance(plan.job, ExecJob):
            grant = gov.acquire_process(t["target_id"], _service_key(t))
        else:
            grant = Grant("none", t["target_id"])
        coro, task = None, None
        try:
            # No await: task creation either commits dispatch or rolls it back.
            with self.db:
                if self.tasks.claim_ready(
                    t["id"],
                    expected_updated_at=t["updated_at"],
                    reason=f"dispatch {plan.job.kind}",
                    lease_owner=self.worker_id,
                    lease_expires_at=time.time() + self.cfg.lease_s,
                ):
                    coro = self.jobs.run(t["id"], plan.job, plan.route)
                    task = asyncio.create_task(coro)
        except BaseException:
            if task is not None:
                task.cancel()
            elif coro is not None:
                coro.close()
            gov.release(grant)
            raise

        if task is None:
            gov.release(grant)
            return False
        task.add_done_callback(partial(self._finished, tid=t["id"], grant=grant))
        self.running[t["id"]] = task
        return True

    def _finished(self, worker: asyncio.Task, *, tid: str, grant: Grant) -> None:
        try:
            # Cancellation can arrive before the coroutine enters its guard.
            if worker.cancelled() and self.tasks.get(tid)["state"] == TaskState.RUNNING:
                self.tasks.transition(tid, TaskState.CANCELLED, reason="cancelled")
            elif not worker.cancelled() and (error := worker.exception()) is not None:
                self._worker_errors.append(error)
        finally:
            self.governor.release(grant)
            self.running.pop(tid, None)
            if self.wake is not None:
                self.wake.set()


def _service_key(task: dict[str, Any]) -> str | None:
    """Identify the host:port a task probes, for per-service process capping."""
    if not task["target_id"]:
        return None
    port = task["params"].get("port")
    if port is None:
        return None
    return f"{task['target_id']}:{task['params'].get('protocol', 'tcp')}/{port}"


__all__ = ["Scheduler", "SchedulerLocked", "WorkspaceMoved"]
