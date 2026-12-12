"""Deterministic, incrementally generated OSAI assessment report."""

from __future__ import annotations

import json
from typing import Any

from .base import Done, StepContext, handler


def _clip(text: str, artifact_id: str, limit: int = 2_000) -> str:
    if len(text) <= limit:
        return text
    head = text[: int(limit * 0.65)]
    tail = text[-int(limit * 0.25) :]
    omitted = len(text) - len(head) - len(tail)
    return f"{head}\n[... {omitted} chars omitted; full output in {artifact_id} ...]\n{tail}"


def _items(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


def _bullets(value: Any) -> str:
    return "\n".join(f"- {item}" for item in _items(value)) or "- Missing"


def _finding_missing(ctx: StepContext, finding: dict) -> list[str]:
    data = finding["data"]
    missing = []
    if not ctx.observations.evidence_for(finding["id"]):
        missing.append("cited evidence")
    for key, label in (
        ("reproduction_steps", "numbered reproduction steps"),
        ("screenshots", "screenshots"),
        ("proof_files", "proof files"),
        ("limitations", "limitations"),
    ):
        if not data.get(key):
            missing.append(label)
    return missing


def _render_target(ctx: StepContext, target: dict, observations: list[dict], executions: list[dict]) -> tuple[str, int]:
    target_id = target["id"]
    findings = [
        observation
        for observation in observations
        if observation["target_id"] == target_id
        and observation["kind"] == "finding"
        and observation["status"] == "validated"
    ]
    access = [
        observation
        for observation in observations
        if observation["target_id"] == target_id and observation["kind"] in {"access", "route", "chain", "proof"}
    ]
    lines = [
        f"## {target['name']} (`{target['address']}`)",
        "",
        "### Objective and prerequisites",
        "",
        _bullets([finding["data"].get("objective", finding["statement"]) for finding in findings]),
        "",
        "### Access path",
        "",
        _bullets([f"{observation['statement']} ({observation['id']})" for observation in access]),
        "",
        "### Commands and relevant output",
        "",
    ]
    target_executions = [execution for execution in executions if execution["target_id"] == target_id]
    if not target_executions:
        lines.append("No executions recorded.")
    for index, execution in enumerate(target_executions, 1):
        lines.extend(
            [
                f"#### Execution {index}: `{execution['id']}`",
                "",
                "```text",
                " ".join(execution["argv"]),
                "```",
                "",
                f"**Status:** {execution['status']} (exit code: {execution['exit_code']})",
                "",
            ]
        )
        for stream in ("stdout", "stderr"):
            artifact_id = execution[f"{stream}_artifact"]
            if artifact_id:
                output = _clip(ctx.artifacts.read_text(artifact_id), artifact_id)
                lines.extend([f"**{stream}:**", "", "```text", output, "```", ""])
        if execution["error"]:
            lines.extend([f"**Error:** {execution['error']}", ""])
    lines.extend(["### Findings and proof", ""])
    missing_count = 0
    if not findings:
        lines.append("No validated findings recorded for this target.")
    for finding in findings:
        data = finding["data"]
        lines.extend(
            [
                f"#### {finding['statement']} (`{finding['id']}`)",
                "",
                f"**Status:** {finding['status']}",
                "",
                "**Scripts and code sources:**",
                "",
                _bullets(data.get("scripts") or data.get("code_sources")),
                "",
                "**Modifications:**",
                "",
                _bullets(data.get("modifications")),
                "",
                "**Screenshots:**",
                "",
                _bullets(data.get("screenshots")),
                "",
                "**Proof files and flags:**",
                "",
                _bullets(data.get("proof_files") or data.get("flags") or data.get("proof")),
                "",
                f"**Points:** {data.get('points', 'Missing')}",
                "",
                "**Reproduction steps:**",
                "",
            ]
        )
        steps = _items(data.get("reproduction_steps"))
        if steps:
            lines.extend(f"{index}. {step}" for index, step in enumerate(steps, 1))
        else:
            lines.append("Missing: validated numbered reproduction steps")
        lines.extend(["", "**Limitations:**", "", _bullets(data.get("limitations")), ""])
        missing = _finding_missing(ctx, finding)
        missing_count += len(missing)
        if missing:
            lines.extend(["**Missing evidence:**", "", _bullets(missing), ""])
    return "\n".join(lines), missing_count


@handler("report.osai")
async def report_osai(ctx: StepContext):
    """Create a new complete report artifact after each invocation."""
    engagement = ctx.engagement_data()
    observations = ctx.observations.query()
    lines = [
        "# OSAI assessment report",
        "",
        "**Human review required before submission.**",
        "",
        "## Scope",
        "",
        "```json",
        json.dumps(engagement["scope"], indent=2),
        "```",
        "",
    ]
    targets = list(engagement["targets"])
    has_engagement_level = any(observation["target_id"] is None for observation in observations) or any(
        execution["target_id"] is None for execution in engagement["executions"]
    )
    if not targets or has_engagement_level:
        targets.append({"id": None, "name": "Engagement-level", "address": "n/a"})
    missing_count = 0
    for target in targets:
        section, missing = _render_target(ctx, target, observations, engagement["executions"])
        lines.extend([section, ""])
        missing_count += missing
    validated = [
        observation
        for observation in observations
        if observation["kind"] == "finding" and observation["status"] == "validated"
    ]
    lines.extend(
        [
            "## Review status",
            "",
            f"- Validated findings: {len(validated)}",
            f"- Missing evidence items: {missing_count}",
            "- Final exploitation narrative and evidence completeness require human review.",
        ]
    )
    artifact = ctx.write_report("\n".join(lines), [finding["id"] for finding in validated], model_output=False)
    return Done(
        {
            "report_artifact": artifact,
            "targets": len(targets),
            "validated_findings": len(validated),
            "missing_items": missing_count,
        }
    )
