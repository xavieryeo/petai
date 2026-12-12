"""Typed records shared between the scheduler, handlers and providers."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field

ReasoningEffort = Literal["low", "medium", "high", "xhigh", "max"]


class TaskState(StrEnum):
    PENDING = "pending"  # dependencies not yet satisfied
    READY = "ready"  # has a pending job, eligible for dispatch
    RUNNING = "running"  # a job is leased to a worker
    WAITING = "waiting"  # waiting on children
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"  # a dependency failed / was cancelled
    EXHAUSTED = "exhausted"  # budget exhausted before objective met
    CANCELLED = "cancelled"
    DEAD_LETTER = "dead_letter"  # needs human investigation


TERMINAL = {
    TaskState.COMPLETED,
    TaskState.FAILED,
    TaskState.BLOCKED,
    TaskState.EXHAUSTED,
    TaskState.CANCELLED,
    TaskState.DEAD_LETTER,
}

# Allowed lifecycle transitions; cancellation/failure permitted from any active state.
TRANSITIONS: dict[TaskState, set[TaskState]] = {
    TaskState.PENDING: {TaskState.READY, TaskState.BLOCKED},
    TaskState.READY: {TaskState.RUNNING},
    TaskState.RUNNING: {
        TaskState.READY,
        TaskState.WAITING,
        TaskState.COMPLETED,
        TaskState.EXHAUSTED,
        TaskState.DEAD_LETTER,
    },
    TaskState.WAITING: {TaskState.READY, TaskState.BLOCKED},
}
for _s in (TaskState.PENDING, TaskState.READY, TaskState.RUNNING, TaskState.WAITING):
    TRANSITIONS[_s] |= {TaskState.CANCELLED, TaskState.FAILED}


class Budget(BaseModel):
    max_invocations: int = 5
    max_retries: int = 2
    max_executions: int = 10
    deadline_s: float | None = None


class Usage(BaseModel):
    invocations: int = 0
    retries: int = 0
    executions: int = 0
    steps: int = 0


class TaskSpec(BaseModel):
    """What callers (CLI, handlers) submit; the scheduler owns the rest."""

    type: str
    objective: str
    target_id: str | None = None
    priority: int = 50
    dependencies: list[str] = Field(default_factory=list)
    budget: Budget = Field(default_factory=Budget)
    params: dict[str, Any] = Field(default_factory=dict)
    context_refs: list[str] = Field(default_factory=list)
    idempotency_key: str | None = None


# ---- jobs: what a task needs next -----------------------------------------


class StepJob(BaseModel):
    kind: Literal["step"] = "step"


class ReasonJob(BaseModel):
    kind: Literal["reason"] = "reason"
    instruction: str
    response_schema: dict[str, Any] | None = None  # JSON schema for structured output
    extra_context: dict[str, Any] = Field(default_factory=dict)
    skills: list[str] = Field(default_factory=list)
    provider: str | None = None
    model: str | None = None


class ExecJob(BaseModel):
    kind: Literal["exec"] = "exec"
    argv: list[str]
    purpose: str
    because: str | None = None
    prompted_by: list[str] = Field(default_factory=list)
    timeout_s: float = 300
    idempotent: bool = False


Job = StepJob | ReasonJob | ExecJob


def parse_job(data: dict[str, Any] | None) -> Job | None:
    if not data:
        return None
    return {"step": StepJob, "reason": ReasonJob, "exec": ExecJob}[data["kind"]].model_validate(data)


# ---- model I/O --------------------------------------------------------------


class ModelRequest(BaseModel):
    task_id: str
    model: str
    system: str
    prompt: str
    effort: ReasoningEffort
    response_schema: dict[str, Any] | None = None
    resume_session: str | None = None


class ModelResponse(BaseModel):
    text: str
    structured: Any = None
    session_id: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


class ProviderError(Exception):
    """Classified provider failure; the governor reacts per kind."""

    kinds = {"timeout", "rate_limited", "quota_exhausted", "auth", "malformed", "unavailable", "other"}

    def __init__(self, kind: str, message: str = "", retry_after_s: float | None = None):
        assert kind in self.kinds, kind
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.retry_after_s = retry_after_s
