"""Task-bound handler capabilities. No process, provider, or database API escapes."""

from copy import deepcopy
from dataclasses import dataclass

from sqlalchemy import select

from ..artifacts import ArtifactStore, EvidenceError
from ..db import Database
from ..engagements import EngagementService
from ..knowledge import KnowledgeBase
from ..orm import Execution
from ..tasks import TaskRegistry
from .base import REGISTRY, StepContext, StepOutcome


class _Artifacts:
    def __init__(self, store: ArtifactStore, engagement_id: str):
        self._store, self._engagement_id = store, engagement_id

    def _check(self, artifact_id: str) -> None:
        if self._store.get(artifact_id)["engagement_id"] != self._engagement_id:
            message = "artifact belongs to another engagement"
            raise EvidenceError(message)

    def read_text(self, artifact_id: str) -> str:
        self._check(artifact_id)
        return self._store.read_text(artifact_id)

    def excerpt(self, artifact_id: str, selector: dict) -> str:
        self._check(artifact_id)
        return self._store.excerpt(artifact_id, selector)


class _Observations:
    def __init__(self, knowledge: KnowledgeBase, task: dict):
        self._knowledge = knowledge
        self._engagement_id = task["engagement_id"]
        self._task_id, self._target_id = task["id"], task["target_id"]

    def get(self, observation_id: str) -> dict:
        observation = self._knowledge.get(observation_id)
        if observation["engagement_id"] != self._engagement_id:
            message = "observation belongs to another engagement"
            raise EvidenceError(message)
        return observation

    def add(self, statement: str, **kw) -> str:
        # Callers cannot choose another task, target, or engagement for a write.
        if kw.get("supersedes"):
            self.get(kw["supersedes"])
        return self._knowledge.add_observation(
            engagement_id=self._engagement_id,
            task_id=self._task_id,
            target_id=self._target_id,
            statement=statement,
            **kw,
        )

    def query(self, **kw) -> list[dict]:
        return self._knowledge.query(self._engagement_id, **kw)

    def evidence_for(self, observation_id: str) -> list[dict]:
        self.get(observation_id)
        return self._knowledge.evidence_for(observation_id)

    def verify(self, observation_id: str) -> list[str]:
        self.get(observation_id)
        return self._knowledge.verify(observation_id)

    def set_status(self, observation_id: str, status: str, *, actor: str, reason: str = "") -> None:
        self.get(observation_id)
        self._knowledge.set_status(observation_id, status, actor=actor, reason=reason)


@dataclass
class StepResult:
    checkpoint: dict
    outcome: StepOutcome


class HandlerRunner:
    def __init__(self, db: Database, tasks: TaskRegistry, artifacts: ArtifactStore, knowledge: KnowledgeBase):
        self._db, self._tasks, self._artifacts, self._knowledge = db, tasks, artifacts, knowledge

    async def run(self, task: dict) -> StepResult | None:
        fn = REGISTRY.get(task["type"])
        if fn is None:
            return None
        checkpoint = deepcopy(task["checkpoint"])
        last = checkpoint.pop("last", None)
        eid, tid = task["engagement_id"], task["id"]
        observations = _Observations(self._knowledge, task)
        target = EngagementService(self._db).target(task["target_id"])

        def submit(spec):
            return self._tasks.create(eid, spec, parent_id=tid)

        def report(body: str, findings: list[str], *, model_output: bool) -> str:
            for finding in findings:
                observations.get(finding)
            with self._db:
                art = self._artifacts.put(
                    body,
                    type="report",
                    engagement_id=eid,
                    producer_id=tid,
                    mime_type="text/markdown",
                    trust_level="model_output" if model_output else "runtime",
                )
                for finding in findings:
                    self._artifacts.link(art, finding, "references")
            return art

        def execution_records(engagement_wide: bool) -> list[dict]:
            stmt = select(Execution)
            if engagement_wide:
                stmt = stmt.where(Execution.engagement_id == eid)
            else:
                stmt = stmt.where(Execution.task_id == tid)
            with self._db.read() as s:
                return [record.to_dict() for record in s.scalars(stmt.order_by(Execution.created_at))]

        def engagement_data() -> dict:
            service = EngagementService(self._db)
            return {
                "scope": service.scope(eid).model_dump(),
                "targets": service.targets(eid),
                "executions": execution_records(True),
            }

        ctx = StepContext(
            task=deepcopy(task),
            checkpoint=checkpoint,
            last=last,
            target=target,
            artifacts=_Artifacts(self._artifacts, eid),
            observations=observations,
            children=submit,
            write_report=report,
            executions=execution_records,
            engagement_data=engagement_data,
        )
        return StepResult(checkpoint, await fn(ctx))
