"""Scheduling observability (computed from the journal) and Obsidian export."""

from __future__ import annotations

import re
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from .artifacts import ArtifactStore
from .db import Database
from .knowledge import KnowledgeBase
from .orm import Event, Execution, Invocation, Observation, Task
from .tasks import TaskRegistry


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    return round(values[min(len(values) - 1, int(p * len(values)))], 3)


def metrics(db: Database) -> dict[str, Any]:
    def counts(column) -> dict[str, int]:
        return dict(s.execute(select(column, func.count()).group_by(column)).all())

    with db.read() as s:
        states = counts(Task.state)
        decisions = list(s.scalars(select(Event.data).where(Event.kind == "scheduler.decision")))
        finished = func.max(Event.ts)
        done = s.execute(
            select(Task.created_at, finished)
            .join(Event, Event.task_id == Task.id)
            .where(Task.state == "completed")
            .group_by(Task.id)
        )
        latencies = [last - created for created, last in done]
        inv = s.execute(
            select(
                func.count().label("n"),
                func.sum(Invocation.status == "error").label("errors"),
                func.sum(Invocation.input_tokens).label("tin"),
                func.sum(Invocation.output_tokens).label("tout"),
                func.avg(Invocation.latency_ms).label("lat"),
            )
        ).one()
        by_model = counts(Invocation.model)
        ex = counts(Execution.status)
        retries = s.scalar(select(func.sum(func.json_extract(Task.usage, "$.retries")))) or 0
        dup = s.scalar(select(func.count()).select_from(Event).where(Event.kind == "task.duplicate"))
        obs = counts(Observation.status)
    waits = [d["waited_s"] for d in decisions]
    per_target: dict[str, int] = defaultdict(int)
    for d in decisions:
        per_target[d["target_group"]] += 1
    completed = states.get("completed", 0)
    return {
        "queue_depth": {
            "ready": states.get("ready", 0),
            "pending": states.get("pending", 0),
            "waiting": states.get("waiting", 0),
        },
        "task_states": states,
        "queue_wait_s": {"p50": _pct(waits, 0.5), "p95": _pct(waits, 0.95), "n": len(waits)},
        "task_latency_s": {"p50": _pct(latencies, 0.5), "p95": _pct(latencies, 0.95)},
        "dispatches_per_target": dict(per_target),
        "fairness_cv": (
            round(statistics.pstdev(per_target.values()) / statistics.mean(per_target.values()), 3)
            if len(per_target) > 1
            else None
        ),
        "invocations": {
            "total": inv.n,
            "errors": inv.errors or 0,
            "by_model": by_model,
            "avg_latency_ms": inv.lat and round(inv.lat),
            "input_tokens": inv.tin or 0,
            "output_tokens": inv.tout or 0,
            "tokens_per_completed_task": round(((inv.tin or 0) + (inv.tout or 0)) / completed) if completed else None,
            "context_to_output_ratio": round(inv.tin / inv.tout, 2) if inv.tout else None,
        },
        "executions": ex,
        "retries": retries,
        "duplicate_task_requests": dup,
        "policy_denials": ex.get("denied", 0),
        "observations": obs,
    }


def export_obsidian(
    engagement_id: str,
    out: Path,
    *,
    db: Database,
    tasks: TaskRegistry,
    knowledge: KnowledgeBase,
    artifacts: ArtifactStore,
) -> int:
    """Generate (never authoritative) Markdown notes with wikilinks for human browsing."""
    out.mkdir(parents=True, exist_ok=True)
    n = 0
    for t in tasks.list(engagement_id=engagement_id):
        body = [f"# {t['id']} · {t['type']}", "", f"**State:** {t['state']}  ", f"**Objective:** {t['objective']}", ""]
        if t["parent_id"]:
            body.append(f"Parent: [[{t['parent_id']}]]")
        for dep in t["dependencies"]:
            body.append(f"Depends on: [[{dep}]]")
        for o in knowledge.for_task(t["id"]):
            body.append(f"- Observation [[{o['id']}]] ({o['status']}): {o['statement']}")
        with db.read() as s:
            executions = list(s.scalars(select(Execution).where(Execution.task_id == t["id"])))
        for e in executions:
            body.append(f"- Execution `{' '.join(e.argv)}` → {e.status} ({e.id})")
        (out / f"{_safe(t['id'])}.md").write_text("\n".join(body) + "\n")
        n += 1
    for o in knowledge.query(engagement_id, statuses=("candidate", "observed", "validated", "rejected", "superseded")):
        body = [
            f"# {o['id']}",
            "",
            o["statement"],
            "",
            f"**Kind:** {o['kind']}  ",
            f"**Status:** {o['status']}  ",
            f"**Author:** {o['author']}  ",
        ]
        if o["task_id"]:
            body.append(f"Task: [[{o['task_id']}]]")
        if o["supersedes_id"]:
            body.append(f"Supersedes: [[{o['supersedes_id']}]]")
        body += ["", "## Evidence"]
        for e in knowledge.evidence_for(o["id"]):
            excerpt = artifacts.excerpt(e["artifact_id"], e["selector"])
            body += [f"{e['relationship']} — {e['artifact_id']} {e['selector']}", "```", excerpt[:2000], "```"]
        (out / f"{_safe(o['id'])}.md").write_text("\n".join(body) + "\n")
        n += 1
    return n


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def explain(db: Database, task_id: str) -> list[dict[str, Any]]:
    with db.read() as s:
        events = s.scalars(select(Event).where(Event.task_id == task_id).order_by(Event.seq))
        return [{"seq": e.seq, "ts": e.ts, "kind": e.kind, **e.data} for e in events]
