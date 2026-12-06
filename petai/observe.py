"""Scheduling observability (computed from the journal) and Obsidian export."""

from __future__ import annotations

import re
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

from .artifacts import ArtifactStore
from .db import Database, loads
from .knowledge import KnowledgeBase
from .tasks import TaskRegistry


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    return round(values[min(len(values) - 1, int(p * len(values)))], 3)


def metrics(db: Database) -> dict[str, Any]:
    states = {r["state"]: r["n"] for r in db.all("SELECT state, COUNT(*) n FROM tasks GROUP BY state")}
    waits = [loads(r["data"])["waited_s"] for r in db.all("SELECT data FROM events WHERE kind='scheduler.decision'")]
    per_target: dict[str, int] = defaultdict(int)
    for r in db.all("SELECT data FROM events WHERE kind='scheduler.decision'"):
        per_target[loads(r["data"])["target_group"]] += 1
    done = db.all(
        "SELECT t.id, t.created_at, MAX(e.ts) AS finished FROM tasks t JOIN events e ON e.task_id=t.id"
        " WHERE t.state='completed' GROUP BY t.id"
    )
    latencies = [r["finished"] - r["created_at"] for r in done]
    inv = db.one(
        "SELECT COUNT(*) n, SUM(status='error') errors, SUM(input_tokens) tin, SUM(output_tokens) tout,"
        " AVG(latency_ms) lat FROM invocations"
    )
    by_model = {r["model"]: r["n"] for r in db.all("SELECT model, COUNT(*) n FROM invocations GROUP BY model")}
    ex = {r["status"]: r["n"] for r in db.all("SELECT status, COUNT(*) n FROM executions GROUP BY status")}
    retries = db.one("SELECT SUM(json_extract(usage,'$.retries')) r FROM tasks")["r"] or 0
    dup = db.one("SELECT COUNT(*) n FROM events WHERE kind='task.duplicate'")["n"]
    obs = {r["status"]: r["n"] for r in db.all("SELECT status, COUNT(*) n FROM observations GROUP BY status")}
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
            "total": inv["n"],
            "errors": inv["errors"] or 0,
            "by_model": by_model,
            "avg_latency_ms": inv["lat"] and round(inv["lat"]),
            "input_tokens": inv["tin"] or 0,
            "output_tokens": inv["tout"] or 0,
            "tokens_per_completed_task": round(((inv["tin"] or 0) + (inv["tout"] or 0)) / completed)
            if completed
            else None,
            "context_to_output_ratio": round(inv["tin"] / inv["tout"], 2) if inv["tout"] else None,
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
        for r in db.all("SELECT id, statement, status FROM observations WHERE task_id=?", (t["id"],)):
            body.append(f"- Observation [[{r['id']}]] ({r['status']}): {r['statement']}")
        for r in db.all("SELECT id, argv, status FROM executions WHERE task_id=?", (t["id"],)):
            body.append(f"- Execution `{' '.join(loads(r['argv']))}` → {r['status']} ({r['id']})")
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
    return [
        {"seq": r["seq"], "ts": r["ts"], "kind": r["kind"], **loads(r["data"])}
        for r in db.all("SELECT * FROM events WHERE task_id=? ORDER BY seq", (task_id,))
    ]
