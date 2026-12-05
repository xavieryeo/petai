"""Handler API. Handlers are cheap, deterministic step functions.

A handler never calls a model or runs a process itself. It returns the next
job it needs (ReasonJob / ExecJob) and the scheduler admits that job against
the resource governor. Results come back on the next step as `ctx.last`.
This is cooperative multitasking at the task level: no slot is held while a
task waits.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from ..models import ExecJob, ReasonJob, TaskSpec

if TYPE_CHECKING:
    from ..runtime import Runtime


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
    rt: "Runtime"
    task: dict[str, Any]
    checkpoint: dict[str, Any]  # mutable; persisted after the step
    last: dict[str, Any] | None  # result of the previous job, if any

    @property
    def params(self) -> dict[str, Any]:
        return self.task["params"]

    @property
    def target(self) -> dict[str, Any] | None:
        if not self.task["target_id"]:
            return None
        return dict(self.rt.db.one("SELECT * FROM targets WHERE id=?", (self.task["target_id"],)))

    def spawn(self, spec: TaskSpec) -> str:
        return self.rt.tasks.create(self.task["engagement_id"], spec, parent_id=self.task["id"])

    def observe(self, statement: str, **kw: Any) -> str:
        kw.setdefault("target_id", self.task["target_id"])
        return self.rt.knowledge.add_observation(
            engagement_id=self.task["engagement_id"], task_id=self.task["id"], statement=statement, **kw
        )


Handler = Callable[[StepContext], Awaitable[StepOutcome]]

REGISTRY: dict[str, Handler] = {}


def handler(name: str) -> Callable[[Handler], Handler]:
    def deco(fn: Handler) -> Handler:
        REGISTRY[name] = fn
        return fn

    return deco
