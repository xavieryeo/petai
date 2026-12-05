"""Hierarchical, event-driven scheduler.

* DAG scheduling decides what CAN run (dependencies satisfied).
* Smooth weighted round robin across targets gives fairness.
* Priority with aging picks the task within a target.
* Resource-aware admission control (the governor) decides whether it may run now.

One asyncio loop, one SQLite connection. Every decision is journalled so you
can explain why task A ran before task B and why a model was chosen.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any

from .artifacts import EvidenceError
from .db import dumps, loads
from .executor import pid_alive
from .governor import Grant
from .handlers import REGISTRY, Done, Fail, StepContext, Wait
from .models import (
    TERMINAL,
    ExecJob,
    ModelRequest,
    ProviderError,
    ReasonJob,
    StepJob,
    TaskState,
    parse_job,
)
from .router import Route
from .runtime import Runtime

FAILED_DEP_STATES = {
    TaskState.FAILED,
    TaskState.BLOCKED,
    TaskState.CANCELLED,
    TaskState.EXHAUSTED,
    TaskState.DEAD_LETTER,
}

WORKER_SYSTEM = """You are a reasoning worker inside PETAI, an orchestration system for an \
authorised security assessment. You do not run tools yourself: you propose actions, and the \
runtime decides whether they are permitted by the engagement scope and executes them.
Rules:
- Only make assertions supported by the evidence provided in the context.
- Cite evidence as artifact ids with 1-based line ranges taken from the numbered excerpts.
- Never cite an artifact id that does not appear in the context.
- Stay strictly within the provided scope. Do not propose actions against other hosts.
- When a response schema is provided, respond with JSON only, matching that schema.
- Otherwise follow the output format requested in the instruction."""


class SchedulerLocked(Exception):
    pass


@dataclass
class Plan:
    task: dict[str, Any]
    job: Any
    route: Route | None
    effective_priority: float


class Scheduler:
    def __init__(self, rt: Runtime):
        self.rt = rt
        self.cfg = rt.config.scheduler
        self.worker_id = f"sched-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.running: dict[str, asyncio.Task] = {}
        self.wake = asyncio.Event()
        self.wrr_current: dict[str, float] = {}
        self._lock_fh = None

    # -- lifecycle ------------------------------------------------------------
    def acquire_lock(self) -> None:
        self._lock_fh = open(self.rt.home / "scheduler.lock", "w")
        try:
            fcntl.flock(self._lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SchedulerLocked("another scheduler is running on this workspace") from exc

    async def run(
        self, *, until_idle: bool = True, max_seconds: float | None = None, max_provider_wait_s: float = 600
    ) -> dict[str, Any]:
        self.acquire_lock()
        self.recover()
        started = time.time()
        try:
            while True:
                self.promote()
                dispatched = 0
                while (plan := self.select()) is not None:
                    self.dispatch(plan)
                    dispatched += 1
                if until_idle and not self.running and not dispatched and not self._worth_waiting(max_provider_wait_s):
                    break
                if max_seconds and time.time() - started > max_seconds:
                    break
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=self.cfg.tick_s)
                except TimeoutError:
                    pass
                self.heartbeat()
        finally:
            for t in self.running.values():
                t.cancel()
            if self.running:
                await asyncio.gather(*self.running.values(), return_exceptions=True)
            if self._lock_fh:
                self._lock_fh.close()
        return self.summary()

    def summary(self) -> dict[str, Any]:
        rows = self.rt.db.all("SELECT state, COUNT(*) n FROM tasks GROUP BY state")
        pending_approvals = self.rt.db.one("SELECT COUNT(*) n FROM approvals WHERE status='pending'")["n"]
        return {"states": {r["state"]: r["n"] for r in rows}, "pending_approvals": pending_approvals}

    def _worth_waiting(self, horizon: float) -> bool:
        """Keep running if READY work is only held back by a provider pause that ends soon."""
        if not self.rt.tasks.list(states=[TaskState.READY]):
            return False
        now = time.time()
        row = self.rt.db.one(
            "SELECT paused_until t FROM provider_state WHERE provider=? AND paused_until > ?",
            (self.rt.config.provider, now),
        )
        return bool(row and row["t"] and row["t"] - now <= horizon)

    # -- recovery (scheduler restart / worker crash) ----------------------------
    def recover(self) -> None:
        """We hold the workspace lock, so any RUNNING task was abandoned by a dead scheduler."""
        for task in self.rt.tasks.list(states=[TaskState.RUNNING]):
            job = parse_job(task["pending_job"])
            if isinstance(job, ExecJob):
                ex = self.rt.db.one(
                    "SELECT * FROM executions WHERE task_id=? AND status IN"
                    " ('requested','running') ORDER BY created_at DESC LIMIT 1",
                    (task["id"],),
                )
                if ex is not None:
                    alive = pid_alive(ex["pid"])
                    if alive:
                        try:
                            os.killpg(ex["pid"], 9)
                        except (ProcessLookupError, PermissionError):
                            pass
                    with self.rt.db:
                        self.rt.db.execute(
                            "UPDATE executions SET status='orphaned', error=? WHERE id=?",
                            (f"scheduler restart; process alive={alive}", ex["id"]),
                        )
                    if not job.idempotent:
                        # A side-effecting action may have partially happened: humans decide.
                        self.rt.tasks.transition(
                            task["id"], TaskState.DEAD_LETTER, reason=f"orphaned non-idempotent execution {ex['id']}"
                        )
                        continue
            usage = task["usage"]
            usage["retries"] += 1
            self.rt.tasks.transition(task["id"], TaskState.READY, reason="recovered after restart", usage=usage)

    def heartbeat(self) -> None:
        expires = time.time() + self.cfg.lease_s
        for tid in self.running:
            self.rt.tasks.update(tid, lease_expires_at=expires)

    # -- promotion: dependency resolution, children, approvals, cancellation ---
    def promote(self) -> None:
        tasks = self.rt.tasks
        now = time.time()
        for t in tasks.list(states=[TaskState.PENDING, TaskState.READY, TaskState.WAITING, TaskState.RUNNING]):
            state = TaskState(t["state"])
            if t["cancel_requested"]:
                if state == TaskState.RUNNING and t["id"] in self.running:
                    self.running[t["id"]].cancel()
                elif state != TaskState.RUNNING:
                    tasks.transition(t["id"], TaskState.CANCELLED, reason="cancel requested")
                continue
            if t["deadline_at"] and now > t["deadline_at"]:
                if t["id"] in self.running:
                    self.running[t["id"]].cancel()
                if state != TaskState.RUNNING:
                    tasks.transition(t["id"], TaskState.FAILED, reason="deadline exceeded", error="deadline exceeded")
                continue
            if state == TaskState.PENDING:
                deps = [tasks.get(d) for d in t["dependencies"]]
                if any(TaskState(d["state"]) in FAILED_DEP_STATES for d in deps):
                    tasks.transition(t["id"], TaskState.BLOCKED, reason="dependency failed")
                elif all(d["state"] == TaskState.COMPLETED for d in deps):
                    tasks.transition(t["id"], TaskState.READY, reason="dependencies satisfied")
            elif state == TaskState.WAITING:
                self._promote_waiting(t)

    def _promote_waiting(self, t: dict[str, Any]) -> None:
        cp = t["checkpoint"]
        if "waiting_on" in cp:
            kids = [self.rt.tasks.get(c) for c in cp["waiting_on"]]
            if all(TaskState(k["state"]) in TERMINAL for k in kids):
                cp.pop("waiting_on")
                cp["last"] = {
                    "kind": "children",
                    "results": {
                        k["id"]: {"state": k["state"], "result": k["result"], "error": k["error"]} for k in kids
                    },
                }
                self.rt.tasks.transition(
                    t["id"], TaskState.READY, reason="children finished", checkpoint=cp, pending_job={"kind": "step"}
                )
        elif "awaiting_approval" in cp:
            ap = self.rt.db.one("SELECT * FROM approvals WHERE id=?", (cp["awaiting_approval"],))
            if ap["status"] == "pending":
                return
            cp.pop("awaiting_approval")
            if ap["status"] == "approved":
                job = json.loads(ap["action"]) | {"approval_id": ap["id"]}
                self.rt.tasks.transition(
                    t["id"], TaskState.READY, reason=f"approval {ap['id']} granted", checkpoint=cp, pending_job=job
                )
            else:
                cp["last"] = {"kind": "exec", "denied": f"human denied approval {ap['id']}"}
                self.rt.tasks.transition(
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
        for t in self.rt.tasks.list(states=[TaskState.READY]):
            if t["cancel_requested"] or t["id"] in self.running:
                continue
            plan = self._plan(t, now, aging)
            if plan is None:
                continue
            key = t["target_id"] or "_engagement"
            groups.setdefault(key, []).append(plan)
            if key not in weights:
                row = (
                    self.rt.db.one("SELECT weight FROM targets WHERE id=?", (t["target_id"],))
                    if t["target_id"]
                    else None
                )
                weights[key] = row["weight"] if row else 1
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
        self.rt.db.event(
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
                "slots": self.rt.governor.snapshot(),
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
        cap = self.rt.config.concurrency.active_targets
        if not cap:
            return []
        in_progress = {
            t["target_id"] for t in self.rt.tasks.list(states=[TaskState.RUNNING, TaskState.WAITING]) if t["target_id"]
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
        row = self.rt.db.one("SELECT created_at FROM targets WHERE id=?", (target_id,))
        return row["created_at"] if row else 0.0

    def _plan(self, t: dict[str, Any], now: float, aging: float) -> Plan | None:
        job = parse_job(t["pending_job"]) or StepJob()
        eff = t["priority"] + aging * (now - (t["ready_since"] or now))
        if isinstance(job, StepJob):
            return Plan(t, job, None, eff)
        if isinstance(job, ExecJob):
            ok, _ = self.rt.governor.can_exec(t["target_id"], _service_key(t))
            return Plan(t, job, None, eff) if ok else None
        for route in self.rt.router.candidates():
            ok, _ = self.rt.governor.can_reason(t["target_id"], route.provider)
            if ok:
                return Plan(t, job, route, eff)
        return None

    # -- dispatch ---------------------------------------------------------------
    def dispatch(self, plan: Plan) -> None:
        t, gov = plan.task, self.rt.governor
        if isinstance(plan.job, ReasonJob):
            grant = gov.acquire_reasoning(t["target_id"], plan.route.provider)
        elif isinstance(plan.job, ExecJob):
            grant = gov.acquire_process(t["target_id"], _service_key(t))
        else:
            grant = Grant("none", t["target_id"])
        self.rt.tasks.transition(
            t["id"],
            TaskState.RUNNING,
            reason=f"dispatch {plan.job.kind}",
            lease_owner=self.worker_id,
            lease_expires_at=time.time() + self.cfg.lease_s,
        )
        coro = {"step": self._run_step, "reason": self._run_reason, "exec": self._run_exec}[plan.job.kind]
        task = asyncio.create_task(coro(t["id"], plan))

        def _done(_: asyncio.Task, tid=t["id"]) -> None:
            gov.release(grant)
            self.running.pop(tid, None)
            self.wake.set()

        task.add_done_callback(_done)
        self.running[t["id"]] = task

    async def _guard(self, task_id: str, coro) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            t = self.rt.tasks.get(task_id)
            if t["state"] == TaskState.RUNNING:
                reason = "deadline exceeded" if t["deadline_at"] and time.time() > t["deadline_at"] else "cancelled"
                new = TaskState.FAILED if reason.startswith("deadline") else TaskState.CANCELLED
                self.rt.tasks.transition(task_id, new, reason=reason, error=reason if new == TaskState.FAILED else None)
        except Exception as exc:  # noqa: BLE001 - infrastructure failure, never crash the loop
            error = f"{type(exc).__name__}: {exc}"
            if self.rt.tasks.get(task_id)["state"] == TaskState.RUNNING:
                self._retry_or(task_id, TaskState.DEAD_LETTER, error, job={"kind": "step"})
            else:
                self.rt.db.event("task.error_after_transition", {"error": error}, task_id=task_id)

    def _retry_or(self, task_id: str, terminal: TaskState, error: str, *, job: dict) -> None:
        t = self.rt.tasks.get(task_id)
        usage = t["usage"]
        usage["retries"] += 1
        if usage["retries"] > t["budget"]["max_retries"]:
            self.rt.tasks.transition(task_id, terminal, reason=f"retries exhausted: {error}", error=error, usage=usage)
        else:
            self.rt.tasks.transition(task_id, TaskState.READY, reason=f"retry: {error}", usage=usage, pending_job=job)

    # -- step jobs: run the handler, apply its outcome ----------------------------
    async def _run_step(self, task_id: str, plan: Plan) -> None:
        await self._guard(task_id, self._step(task_id))

    async def _step(self, task_id: str) -> None:
        t = self.rt.tasks.get(task_id)
        fn = REGISTRY.get(t["type"])
        if fn is None:
            self.rt.tasks.transition(
                task_id,
                TaskState.DEAD_LETTER,
                reason=f"no handler for {t['type']}",
                error=f"no handler for {t['type']}",
            )
            return
        cp = t["checkpoint"]
        last = cp.pop("last", None)
        ctx = StepContext(self.rt, t, cp, last)
        outcome = await fn(ctx)
        usage = t["usage"]
        usage["steps"] += 1
        self._apply(t, ctx, outcome, usage)

    def _apply(self, t: dict[str, Any], ctx: StepContext, outcome: Any, usage: dict) -> None:
        tid, cp, tasks = t["id"], ctx.checkpoint, self.rt.tasks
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
            raise TypeError(f"handler returned {outcome!r}")

    def _apply_exec(self, t: dict[str, Any], cp: dict, job: ExecJob, usage: dict) -> None:
        tid, tasks = t["id"], self.rt.tasks
        if usage["executions"] >= t["budget"]["max_executions"]:
            tasks.transition(tid, TaskState.EXHAUSTED, reason="execution budget exhausted", checkpoint=cp, usage=usage)
            return
        address = None
        if t["target_id"]:
            address = self.rt.db.one("SELECT address FROM targets WHERE id=?", (t["target_id"],))["address"]
        decision = self.rt.policy(t["engagement_id"]).check_exec(job.argv, target_address=address, now=time.time())
        if not decision.allowed:
            ex_id = self.rt.executor.record_denied(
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
        if decision.needs_approval and not job.approval_id:
            with self.rt.db:
                ap_id = self.rt.db.next_id("APR")
                self.rt.db.execute(
                    "INSERT INTO approvals(id, task_id, engagement_id, action, reason, status, created_at)"
                    " VALUES (?,?,?,?,?,'pending',?)",
                    (ap_id, tid, t["engagement_id"], job.model_dump_json(), decision.reason, time.time()),
                )
                self.rt.db.event(
                    "approval.requested",
                    {"id": ap_id, "argv": job.argv, "reason": decision.reason},
                    task_id=tid,
                    engagement_id=t["engagement_id"],
                )
            cp["awaiting_approval"] = ap_id
            tasks.transition(tid, TaskState.WAITING, reason=f"awaiting approval {ap_id}", checkpoint=cp, usage=usage)
            return
        tasks.transition(
            tid, TaskState.READY, reason="needs execution", checkpoint=cp, usage=usage, pending_job=job.model_dump()
        )

    # -- exec jobs ------------------------------------------------------------------
    async def _run_exec(self, task_id: str, plan: Plan) -> None:
        await self._guard(task_id, self._exec(task_id, plan.job))

    async def _exec(self, task_id: str, job: ExecJob) -> None:
        t = self.rt.tasks.get(task_id)
        res = await self.rt.executor.run(
            task_id=task_id,
            engagement_id=t["engagement_id"],
            target_id=t["target_id"],
            argv=job.argv,
            purpose=job.purpose,
            timeout_s=job.timeout_s,
        )
        t = self.rt.tasks.get(task_id)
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
        self.rt.tasks.transition(
            task_id,
            TaskState.READY,
            reason=f"execution {res.status}",
            checkpoint=cp,
            usage=usage,
            pending_job={"kind": "step"},
        )

    # -- reasoning jobs -------------------------------------------------------------
    async def _run_reason(self, task_id: str, plan: Plan) -> None:
        await self._guard(task_id, self._reason(task_id, plan.job, plan.route))

    async def _reason(self, task_id: str, job: ReasonJob, route: Route) -> None:
        rt = self.rt
        t = rt.tasks.get(task_id)
        eid = t["engagement_id"]
        bundle = rt.context.build(t, scope=rt.scope(eid).model_dump(), extra=job.extra_context)
        inv_id = rt.db.next_id("INV")
        ctx_art = rt.artifacts.put_json(
            {
                "system": WORKER_SYSTEM,
                "instruction": job.instruction,
                "context": bundle,
                "response_schema": job.response_schema,
                "provider": route.provider,
                "model": route.model,
                "effort": route.effort,
            },
            type="context",
            engagement_id=eid,
            target_id=t["target_id"],
            trust_level="runtime",
        )
        prompt = (
            f"## Instruction\n{job.instruction}\n\n## Context (JSON)\n{json.dumps(bundle, indent=1, default=str)}"
            + (f"\n\n## Response schema\n{json.dumps(job.response_schema)}" if job.response_schema else "")
        )
        req = ModelRequest(
            task_id=task_id,
            model=route.model,
            system=WORKER_SYSTEM,
            prompt=prompt,
            effort=route.effort,
            response_schema=job.response_schema,
            timeout_s=rt.config.providers[route.provider].timeout_s,
        )
        started = time.time()
        error: ProviderError | None = None
        resp = None
        try:
            resp = await rt.providers[route.provider].invoke(req)
        except ProviderError as exc:
            error = exc
        latency = int((time.time() - started) * 1000)
        resp_art = None
        if resp is not None:
            resp_art = rt.artifacts.put(
                resp.text,
                type="model_response",
                engagement_id=eid,
                target_id=t["target_id"],
                trust_level="model_output",
                mime_type="application/json" if job.response_schema else "text/plain",
            )
        with rt.db:
            rt.db.execute(
                "INSERT INTO invocations(id, task_id, engagement_id, provider, model, status, error_kind,"
                " context_artifact, response_artifact, session_id, input_tokens, output_tokens, latency_ms,"
                " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    inv_id,
                    task_id,
                    eid,
                    route.provider,
                    route.model,
                    "error" if error else "ok",
                    error.kind if error else None,
                    ctx_art,
                    resp_art,
                    resp.session_id if resp else None,
                    resp.input_tokens if resp else None,
                    resp.output_tokens if resp else None,
                    latency,
                    time.time(),
                ),
            )
            rt.artifacts.add_node(
                inv_id, "invocation", eid, {"provider": route.provider, "model": route.model, "effort": route.effort}
            )
            rt.artifacts.link(task_id, inv_id, "performed")
            rt.artifacts.link(inv_id, ctx_art, "consumed")
            if resp_art:
                rt.artifacts.link(inv_id, resp_art, "produced")
            for ex in bundle["recent_executions"]:
                if ex.get("stdout_artifact"):
                    rt.artifacts.link(ex["stdout_artifact"], inv_id, "interpreted_by")
            rt.db.event(
                "invocation.finished",
                {
                    "invocation": inv_id,
                    "provider": route.provider,
                    "model": route.model,
                    "effort": route.effort,
                    "status": "error" if error else "ok",
                    "error": str(error) if error else None,
                    "latency_ms": latency,
                },
                task_id=task_id,
                engagement_id=eid,
            )

        t = rt.tasks.get(task_id)
        usage, cp = t["usage"], t["checkpoint"]
        if error is not None:
            rt.governor.record_failure(route.provider, error.kind, error.retry_after_s)
            if error.kind in ("quota_exhausted", "auth"):
                # Not the task's fault: requeue without charging its retry budget.
                rt.tasks.transition(
                    task_id,
                    TaskState.READY,
                    reason=f"provider {route.provider}: {error.kind}",
                    pending_job=job.model_dump(),
                )
            else:
                self._retry_or(task_id, TaskState.FAILED, str(error), job=job.model_dump())
            return
        rt.governor.record_success(route.provider)
        usage["invocations"] += 1
        cp["session_id"] = resp.session_id
        structured = resp.structured
        if job.response_schema:
            structured, problem = _validate(structured if structured is not None else resp.text, job.response_schema)
            if problem:
                # Bounded correction: ask again with the validation error, charged to retries.
                usage["retries"] += 1
                if (
                    usage["retries"] > t["budget"]["max_retries"]
                    or usage["invocations"] >= t["budget"]["max_invocations"]
                ):
                    rt.tasks.transition(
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
                    rt.tasks.transition(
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
        rt.tasks.transition(
            task_id,
            TaskState.READY,
            reason=f"invocation {inv_id} ok",
            usage=usage,
            checkpoint=cp,
            pending_job={"kind": "step"},
        )


def _service_key(task: dict[str, Any]) -> str | None:
    """Identify the host:port a task probes, for per-service process capping."""
    if not task["target_id"]:
        return None
    port = task["params"].get("port")
    if port is None:
        return None
    return f"{task['target_id']}:{task['params'].get('protocol', 'tcp')}/{port}"


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.M)


def _validate(value: Any, schema: dict[str, Any]) -> tuple[Any, str | None]:
    """Light structural validation (type + required keys, recursively for objects)."""
    if isinstance(value, str):
        try:
            value = json.loads(_FENCE.sub("", value.strip()))
        except ValueError as exc:
            return None, f"response is not valid JSON ({exc})"
    problem = _check(value, schema, "$")
    return value, problem


def _check(value: Any, schema: dict[str, Any], path: str) -> str | None:
    types = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float), "boolean": bool}
    st = schema.get("type")
    if isinstance(st, str) and st in types and not isinstance(value, types[st]):
        return f"{path}: expected {st}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{path}: {value!r} not in {schema['enum']}"
    if st == "object":
        for key in schema.get("required", []):
            if key not in value:
                return f"{path}: missing required key {key!r}"
        for key, sub in schema.get("properties", {}).items():
            if key in value and value[key] is not None:
                if p := _check(value[key], sub, f"{path}.{key}"):
                    return p
    if st == "array" and "items" in schema:
        for i, item in enumerate(value):
            if p := _check(item, schema["items"], f"{path}[{i}]"):
                return p
    return None


__all__ = ["Scheduler", "SchedulerLocked", "EvidenceError", "dumps", "loads"]
