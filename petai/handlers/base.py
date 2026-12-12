"""Handler API. Handlers are cheap, deterministic step functions.

A handler never calls a model or runs a process itself. It returns the next
job it needs (ReasonJob / ExecJob) and the scheduler admits that job against
the resource governor. Results come back on the next step as `ctx.last`.
This is cooperative multitasking at the task level: no slot is held while a
task waits.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..models import ExecJob, ReasonJob, TaskSpec


class ArtifactReader(Protocol):
    def read_text(self, artifact_id: str) -> str: ...
    def excerpt(self, artifact_id: str, selector: dict) -> str: ...
    def node_exists(self, node_id: str) -> bool: ...
    def node_type(self, node_id: str) -> str | None: ...


class Observations(Protocol):
    def add(self, statement: str, **kw: Any) -> str: ...
    def get(self, observation_id: str) -> dict: ...
    def query(self, **kw: Any) -> list[dict]: ...
    def evidence_for(self, observation_id: str) -> list[dict]: ...
    def verify(self, observation_id: str) -> list[str]: ...
    def set_status(self, observation_id: str, status: str, *, actor: str, reason: str = "") -> None: ...


class ReportWriter(Protocol):
    def __call__(self, body: str, findings: list[str], *, model_output: bool) -> str: ...


class TrailData(Protocol):
    def __call__(self) -> dict: ...


@dataclass
class Done:
    result: dict[str, Any] = field(default_factory=dict)


@dataclass
class Fail:
    error: str


@dataclass
class Wait:
    """Suspend until the given child tasks reach a terminal state."""

    children: list[str]


StepOutcome = Done | Fail | Wait | ReasonJob | ExecJob


@dataclass
class StepContext:
    task: dict[str, Any]
    checkpoint: dict[str, Any]  # mutable; persisted after the step
    last: dict[str, Any] | None  # result of the previous job, if any
    target: dict[str, Any] | None
    artifacts: ArtifactReader
    observations: Observations
    children: Callable[[TaskSpec], str]
    write_report: ReportWriter
    executions: Callable[[bool], list[dict[str, Any]]]
    engagement_data: Callable[[], dict[str, Any]]
    trail_data: TrailData

    @property
    def params(self) -> dict[str, Any]:
        return self.task["params"]

    def spawn(self, spec: TaskSpec) -> str:
        return self.children(spec)

    def observe(self, statement: str, **kw: Any) -> str:
        return self.observations.add(statement, **kw)


Handler = Callable[[StepContext], Awaitable[StepOutcome]]

REGISTRY: dict[str, Handler] = {}


def handler(name: str) -> Callable[[Handler], Handler]:
    def deco(fn: Handler) -> Handler:
        REGISTRY[name] = fn
        return fn

    return deco
