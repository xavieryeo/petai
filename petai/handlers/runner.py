"""Task-bound handler capabilities. No process, provider, or database API escapes."""

from copy import deepcopy
from dataclasses import dataclass

from sqlalchemy import select

from ..artifacts import ArtifactStore, EvidenceError
from ..db import Database
from ..engagements import EngagementService
from ..knowledge import KnowledgeBase
from ..orm import Edge, Execution, Observation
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

    def node_exists(self, node_id: str) -> bool:
        node = self._store.node(node_id)
        return node is not None and node["engagement_id"] == self._engagement_id

    def node_type(self, node_id: str) -> str | None:
        """Return the node's type if it exists in this engagement, else None."""
        node = self._store.node(node_id)
        if node is not None and node["engagement_id"] == self._engagement_id:
            return node["type"]
        return None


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

        def trail_data() -> dict:
            """Gather everything the trail report needs: executions, edges, observations, output."""
            with self._db.read() as s:
                execs = [
                    e.to_dict()
                    for e in s.scalars(
                        select(Execution).where(Execution.engagement_id == eid).order_by(Execution.created_at)
                    )
                ]
                # prompted_by edges for each execution
                edges: dict[str, list[str]] = {}
                for e in execs:
                    rows = s.execute(
                        select(Edge.destination_id).where(
                            Edge.source_id == e["id"],
                            Edge.relationship == "prompted_by",
                        )
                    )
                    refs = [r[0] for r in rows]
                    if refs:
                        edges[e["id"]] = refs
                # Gather observations referenced by prompted_by
                all_obs_ids = {ref for refs in edges.values() for ref in refs if ref.startswith("OBS")}
                obs_map = {}
                for obs in s.scalars(select(Observation).where(Observation.id.in_(all_obs_ids))):
                    obs_map[obs.id] = {"id": obs.id, "statement": obs.statement, "kind": obs.kind}
                # Reverse lookup: observation -> set of executions that produced
                # evidence for it.  Chain: EXEC --produced--> ART --supports/contradicts--> OBS
                obs_to_exec: dict[str, set[str]] = {}
                if all_obs_ids:
                    # ART --supports/contradicts--> OBS  =>  for each OBS find its ART(s)
                    art_obs: dict[str, set[str]] = {}
                    for row in s.execute(
                        select(Edge.source_id, Edge.destination_id).where(
                            Edge.destination_id.in_(all_obs_ids),
                            Edge.relationship.in_(("supports", "contradicts")),
                        )
                    ):
                        art_obs.setdefault(row[1], set()).add(row[0])
                    # EXEC --produced--> ART  =>  for each ART find its EXEC
                    all_art_ids = {aid for aids in art_obs.values() for aid in aids}
                    art_to_exec: dict[str, str] = {}
                    if all_art_ids:
                        for row in s.execute(
                            select(Edge.source_id, Edge.destination_id).where(
                                Edge.destination_id.in_(all_art_ids),
                                Edge.relationship == "produced",
                            )
                        ):
                            art_to_exec[row[1]] = row[0]
                    # Map through: obs -> art(s) -> exec(s)
                    for obs_id, a_ids in art_obs.items():
                        exec_set = {art_to_exec[a] for a in a_ids if a in art_to_exec}
                        if exec_set:
                            obs_to_exec[obs_id] = exec_set
                    # Fallback for orphaned observations (no supports/contradicts
                    # edges): trace via Observation.task_id -> most recent execution
                    # on that task that was created before the observation.
                    orphaned = all_obs_ids - obs_to_exec.keys()
                    if orphaned:
                        task_execs: dict[str, list[tuple[float, str]]] = {}
                        for e in execs:
                            task_execs.setdefault(e["task_id"], []).append((e["created_at"], e["id"]))
                        for obs in s.scalars(select(Observation).where(Observation.id.in_(orphaned))):
                            if obs.task_id and obs.task_id in task_execs:
                                prior = [eid for ts, eid in task_execs[obs.task_id] if ts < obs.created_at]
                                if prior:
                                    obs_to_exec[obs.id] = {prior[-1]}
            # Read output text for each execution's artifacts
            outputs: dict[str, dict[str, str]] = {}
            for e in execs:
                out = {}
                if e.get("stdout_artifact"):
                    try:
                        out["stdout"] = self._artifacts.read_text(e["stdout_artifact"])
                    except KeyError, OSError:
                        out["stdout"] = "(artifact unreadable)"
                if e.get("stderr_artifact"):
                    try:
                        out["stderr"] = self._artifacts.read_text(e["stderr_artifact"])
                    except KeyError, OSError:
                        out["stderr"] = "(artifact unreadable)"
                if out:
                    outputs[e["id"]] = out
            # Resolve targets
            targets: dict[str, dict] = {}
            target_ids = {e["target_id"] for e in execs if e.get("target_id")}
            for tid_ref in target_ids:
                t = EngagementService(self._db).target(tid_ref)
                if t:
                    targets[tid_ref] = t
            return {
                "executions": execs,
                "prompted_by": edges,
                "observations": obs_map,
                "obs_to_exec": obs_to_exec,
                "outputs": outputs,
                "targets": targets,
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
            trail_data=trail_data,
        )
        return StepResult(checkpoint, await fn(ctx))
