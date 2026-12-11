"""Built-in task types.

recon.port_scan   Run nmap, parse XML in Python, record services, spawn triage.
agent.investigate Model-driven loop: reason -> propose action -> policy -> exec -> reason ...
review.finding    Evidence review in a fresh Claude invocation.
report.draft      Evidence-backed report from validated knowledge.
report.trail      Deterministic decision trail: every execution with reasoning and full output.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

from ..artifacts import EvidenceError
from ..models import Budget, ExecJob, ReasonJob, TaskSpec
from .base import Done, Fail, StepContext, Wait, handler

# ---------------------------------------------------------------------------
# recon.port_scan (deterministic)
# ---------------------------------------------------------------------------


@handler("recon.port_scan")
async def port_scan(ctx: StepContext):
    target = ctx.target
    if target is None:
        return Fail("recon.port_scan requires a target")
    last = ctx.last
    if last is None:
        argv = ["nmap", "-sV", "-Pn", "-oX", "-"]
        argv += ctx.params.get("extra_args", ["--top-ports", "100"])
        argv.append(target["address"])
        return ExecJob(
            argv=argv,
            purpose="Enumerate listening services",
            idempotent=True,
            timeout_s=ctx.params.get("timeout_s", 900),
        )
    if last["kind"] == "exec":
        if last.get("denied"):
            return Fail(f"scan denied by policy: {last['denied']}")
        if last["status"] != "completed":
            return Fail(f"nmap {last['status']}: {last.get('error') or last.get('exit_code')}")
        services = parse_nmap(ctx.artifacts.read_text(last["stdout_artifact"]))
        children = []
        for svc in services:
            ctx.observe(
                f"{svc['protocol']}/{svc['port']} open: {svc['label']}",
                kind="service",
                data=svc,
                status="observed",
                author="parser:nmap",
                evidence=[{"artifact_id": last["stdout_artifact"], "lines": [svc["line"], svc["line"]]}],
            )
            if ctx.params.get("triage", True):
                children.append(
                    ctx.spawn(
                        TaskSpec(
                            type="agent.investigate",
                            objective=(
                                f"Triage {svc['label']} on {target['address']}:{svc['port']}/{svc['protocol']}."
                                " Establish what it is and whether it warrants deeper testing."
                            ),
                            priority=ctx.task["priority"] - 5,
                            budget=Budget(max_invocations=4, max_executions=3),
                            params={"port": svc["port"], "protocol": svc["protocol"], "max_depth": 1},
                            context_refs=[last["stdout_artifact"]],
                            idempotency_key=f"triage:{target['id']}:{svc['protocol']}/{svc['port']}",
                        )
                    )
                )
        ctx.checkpoint["services"] = len(services)
        return Wait(children)
    return Done({"services": ctx.checkpoint.get("services", 0)})


def parse_nmap(xml_text: str) -> list[dict[str, Any]]:
    if "<!ENTITY" in xml_text:
        raise ValueError("refusing XML with entity declarations")
    root = ET.fromstring(xml_text)
    lines = xml_text.splitlines()
    out = []
    for port in root.iter("port"):
        state = port.find("state")
        if state is None or state.get("state") != "open":
            continue
        svc = port.find("service")
        name = svc.get("name", "unknown") if svc is not None else "unknown"
        product = " ".join(filter(None, [svc.get("product"), svc.get("version")])) if svc is not None else ""
        pid, proto = port.get("portid"), port.get("protocol")
        needle = f'protocol="{proto}" portid="{pid}"'
        line = next((i for i, l in enumerate(lines, 1) if needle in l), 1)
        out.append(
            {
                "port": int(pid),
                "protocol": proto,
                "service": name,
                "product": product,
                "label": f"{name} {product}".strip(),
                "line": line,
            }
        )
    return out


# ---------------------------------------------------------------------------
# agent.investigate (model-driven loop)
# ---------------------------------------------------------------------------

INVESTIGATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["observations", "next_action"],
    "properties": {
        "observations": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["statement", "kind", "evidence"],
                "properties": {
                    "statement": {"type": "string"},
                    "kind": {"type": "string", "enum": ["fact", "service", "finding", "note"]},
                    "confidence": {"type": "number"},
                    "evidence": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["artifact_id", "lines"],
                            "properties": {
                                "artifact_id": {"type": "string"},
                                "lines": {"type": "array", "items": {"type": "integer"}},
                            },
                        },
                    },
                },
            },
        },
        "next_action": {
            "type": "object",
            "required": ["type"],
            "properties": {
                "type": {"type": "string", "enum": ["exec", "spawn", "done"]},
                "argv": {"type": "array", "items": {"type": "string"}},
                "purpose": {"type": "string"},
                "because": {
                    "type": "string",
                    "description": "One-sentence rationale: why this command, now.",
                },
                "prompted_by": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "IDs of observations or executions that prompted this action.",
                },
                "objectives": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
            },
        },
    },
}

INVESTIGATE_INSTRUCTION = """Work towards the task objective.
1. Record new observations strictly supported by the numbered output in context
   (cite artifact_id and [first_line, last_line]). Use kind "finding" only for security-relevant issues.
2. Choose ONE next_action:
   - "exec": a single command as argv (no shell), naming only hosts in scope.
     REQUIRED for exec: "because" (one sentence: why this command, right now)
     and "prompted_by" (list of OBS/EXEC IDs whose results led to this action;
     empty only for the very first action when nothing precedes it).
     To use a credential from available_secrets, put ${secret:NAME} in an argv
     item (e.g. "elastic:${secret:elk_pass}"); its value is filled in at run
     time and is never shown to you. A host-bound secret only works in a command
     confined to its hosts.
   - "spawn": list narrower sub-objectives for separate tasks (only if genuinely independent).
   - "done": the objective is met or cannot be advanced; give a short summary.
Prefer the least intrusive action that answers the question. Do not repeat a command already in recent_executions."""


def _validate_refs(ctx: StepContext, refs: list[str]) -> list[str]:
    """Return IDs that do not exist as nodes in this engagement."""
    return [r for r in refs if not ctx.artifacts.node_exists(r)]


@handler("agent.investigate")
async def investigate(ctx: StepContext):
    cp, last = ctx.checkpoint, ctx.last
    feedback: dict[str, Any] = {}
    if last and last["kind"] == "reason":
        out = last["structured"] or {}
        rejected = []
        for o in out.get("observations", []):
            try:
                ctx.observe(
                    o["statement"],
                    kind=o.get("kind", "fact"),
                    confidence=o.get("confidence"),
                    status="candidate",
                    author=f"model:{last['invocation_id']}",
                    evidence=[
                        {"artifact_id": e["artifact_id"], "lines": e["lines"][:2]}
                        for e in o.get("evidence", [])
                        if len(e.get("lines", [])) >= 2
                    ],
                )
            except (EvidenceError, KeyError) as exc:
                rejected.append({"statement": o.get("statement"), "reason": str(exc)})
        cp["rejected_observations"] = rejected
        action = out.get("next_action", {})
        kind = action.get("type")
        if kind == "exec" and action.get("argv"):
            # Validate prompted_by IDs are real nodes in this engagement.
            prompted_by = [str(ref) for ref in action.get("prompted_by", [])]
            bad_refs = _validate_refs(ctx, prompted_by)
            if bad_refs:
                feedback["invalid_prompted_by"] = bad_refs
            else:
                return ExecJob(
                    argv=[str(a) for a in action["argv"]],
                    purpose=action.get("purpose", "")[:300],
                    because=action.get("because", "")[:300] or None,
                    prompted_by=prompted_by,
                    timeout_s=ctx.params.get("timeout_s", 300),
                )
        if kind == "spawn" and action.get("objectives"):
            if ctx.task["depth"] >= ctx.params.get("max_depth", 2):
                feedback["spawn_refused"] = "maximum task depth reached; continue yourself or finish"
            else:
                kids = [
                    ctx.spawn(
                        TaskSpec(
                            type="agent.investigate",
                            objective=obj[:500],
                            priority=ctx.task["priority"] - 5,
                            budget=Budget(max_invocations=3, max_executions=3),
                            params={"max_depth": ctx.params.get("max_depth", 2)},
                        )
                    )
                    for obj in action["objectives"][:5]
                ]
                return Wait(kids)
        if kind == "done":
            return Done({"summary": action.get("summary", "")})
    elif last and last["kind"] == "exec" and last.get("denied"):
        feedback["previous_action_denied"] = last["denied"]
    elif last and last["kind"] == "children":
        feedback["subtask_results"] = last["results"]
    if cp.get("rejected_observations"):
        feedback["rejected_observations"] = cp["rejected_observations"]
    return ReasonJob(
        instruction=INVESTIGATE_INSTRUCTION,
        response_schema=INVESTIGATE_SCHEMA,
        extra_context={"feedback": feedback} if feedback else {},
    )


# ---------------------------------------------------------------------------
# review.finding (independent review)
# ---------------------------------------------------------------------------

REVIEW_SCHEMA = {
    "type": "object",
    "required": ["verdict", "rationale"],
    "properties": {
        "verdict": {"type": "string", "enum": ["validated", "rejected", "uncertain"]},
        "rationale": {"type": "string"},
    },
}


@handler("review.finding")
async def review_finding(ctx: StepContext):
    kb = ctx.observations
    obs_id = ctx.params["observation_id"]
    if ctx.last is None:
        problems = kb.verify(obs_id)
        if problems:
            kb.set_status(obs_id, "rejected", actor="runtime", reason="; ".join(problems))
            return Done({"verdict": "rejected", "rationale": "evidence integrity check failed"})
        obs = kb.get(obs_id)
        evidence = [
            {
                "artifact_id": e["artifact_id"],
                "selector": e["selector"],
                "excerpt": ctx.artifacts.excerpt(e["artifact_id"], e["selector"]),
            }
            for e in kb.evidence_for(obs_id)
        ]
        return ReasonJob(
            instruction=(
                "Independently assess whether the observation is justified by the cited evidence "
                "alone. Be sceptical: reject over-claims. Agreement is not proof."
            ),
            response_schema=REVIEW_SCHEMA,
            extra_context={
                "observation": {k: obs[k] for k in ("id", "statement", "kind", "data")},
                "cited_evidence": evidence,
            },
        )
    out = ctx.last["structured"]
    if out["verdict"] in ("validated", "rejected"):
        kb.set_status(obs_id, out["verdict"], actor=f"model:{ctx.last['invocation_id']}", reason=out["rationale"])
    return Done(out)


# ---------------------------------------------------------------------------
# report.draft
# ---------------------------------------------------------------------------


@handler("report.draft")
async def report_draft(ctx: StepContext):
    kb = ctx.observations
    statuses = ("validated",) if ctx.params.get("validated_only") else ("validated", "observed", "candidate")
    findings = kb.query(kind="finding", statuses=statuses)
    services = kb.query(kind="service", statuses=("observed", "validated"))
    if ctx.last is None and findings and ctx.params.get("use_model", True):
        return ReasonJob(
            instruction=(
                "Draft a concise technical report in Markdown. Use only the findings provided; "
                "cite each finding by its OBS id. Mark unvalidated findings as such."
            ),
            extra_context={
                "findings": [{k: f[k] for k in ("id", "statement", "status", "confidence")} for f in findings]
            },
        )
    if ctx.last and ctx.last["kind"] == "reason":
        body = ctx.last["text"]
    else:
        body = (
            "# Assessment report\n\n## Services\n"
            + "\n".join(f"- {s['statement']} ({s['id']})" for s in services)
            + "\n\n## Findings\n"
            + ("\n".join(f"- [{f['status']}] {f['statement']} ({f['id']})" for f in findings) or "None recorded.")
        )
    art = ctx.write_report(body, [f["id"] for f in findings], model_output=bool(ctx.last))
    return Done({"report_artifact": art, "findings": len(findings)})


# ---------------------------------------------------------------------------
# report.trail (deterministic decision trail)
# ---------------------------------------------------------------------------


def _extract_critical_path(data: dict[str, Any]) -> list[str]:
    """Walk the prompted_by DAG backward from the last execution to find the causal chain.

    Returns an ordered list of execution IDs that form the critical path — the
    steps that actually led to the goal.  Dead ends (executions not in the chain)
    are excluded.  Fully deterministic: graph traversal, no model.
    """
    execs = data["executions"]
    if not execs:
        return []

    prompted_by = data["prompted_by"]  # exec_id -> [obs/exec ids]
    obs_to_exec = data.get("obs_to_exec", {})  # obs_id -> exec_id that produced evidence
    exec_ids = {e["id"] for e in execs}

    # Walk backward from the last execution
    on_path: set[str] = set()
    stack = [execs[-1]["id"]]
    while stack:
        node = stack.pop()
        if node in on_path:
            continue
        if node in exec_ids:
            on_path.add(node)
        refs = prompted_by.get(node, [])
        for ref in refs:
            if ref in exec_ids:
                # Direct execution reference
                stack.append(ref)
            elif ref in obs_to_exec:
                # Observation — trace back to the execution that produced it
                stack.append(obs_to_exec[ref])

    # Return in chronological order
    return [e["id"] for e in execs if e["id"] in on_path]


def _render_trail(data: dict[str, Any]) -> str:
    """Render a deterministic decision-trail report from structured execution data.

    Groups executions by target, renders each chronologically with the agent's
    recorded reasoning (because), prompted-by links, command, and full output.
    No model is involved: the report is a view over the provenance graph.
    """
    execs = data["executions"]
    prompted_by = data["prompted_by"]
    obs_map = data["observations"]
    outputs = data["outputs"]
    targets = data["targets"]

    if not execs:
        return "# Decision trail\n\nNo executions recorded."

    # Group by target (None-target goes under "Engagement")
    grouped: dict[str | None, list[dict]] = {}
    for e in execs:
        grouped.setdefault(e.get("target_id"), []).append(e)

    lines = ["# Decision trail\n"]
    step = 0

    for target_id, group in grouped.items():
        if target_id and target_id in targets:
            t = targets[target_id]
            lines.append(f"## {t.get('name', target_id)} (`{t.get('address', '?')}`)\n")
        elif target_id:
            lines.append(f"## Target {target_id}\n")
        else:
            lines.append("## Engagement-level\n")

        for e in group:
            step += 1
            ex_id = e["id"]
            argv = e.get("argv", [])
            # Reconstruct the command line from argv (placeholders, not values).
            cmd = " ".join(argv) if argv else "(no command)"
            status = e.get("status", "?")
            exit_code = e.get("exit_code")
            purpose = e.get("purpose", "")
            because = e.get("because", "")

            lines.append(f"### Step {step}: `{ex_id}`\n")

            if purpose:
                lines.append(f"**Purpose:** {purpose}\n")

            if because:
                lines.append(f"**Because:** {because}\n")

            # Prompted-by references
            refs = prompted_by.get(ex_id, [])
            if refs:
                ref_parts = []
                for ref in refs:
                    if ref in obs_map:
                        obs = obs_map[ref]
                        ref_parts.append(f"- `{ref}` — {obs['statement']}")
                    else:
                        # Execution or other node — just cite the ID
                        ref_parts.append(f"- `{ref}`")
                lines.append("**Prompted by:**\n" + "\n".join(ref_parts) + "\n")

            lines.append(f"**Command:**\n```\n{cmd}\n```\n")
            lines.append(f"**Status:** {status}")
            if exit_code is not None:
                lines[-1] += f" (exit {exit_code})"
            lines.append("")

            # Full output
            out = outputs.get(ex_id, {})
            if out.get("stdout"):
                lines.append("**stdout:**\n```\n" + out["stdout"].rstrip() + "\n```\n")
            if out.get("stderr"):
                lines.append("**stderr:**\n```\n" + out["stderr"].rstrip() + "\n```\n")

            lines.append("---\n")

    return "\n".join(lines)


def _render_path(data: dict[str, Any], path_ids: list[str]) -> str:
    """Render only the critical-path executions: the causal chain from first step to goal.

    Same format as _render_trail but includes only steps on the path and numbers
    them sequentially.  Dead ends are excluded.
    """
    if not path_ids:
        return "# Attack path\n\nNo causal chain found."

    execs = data["executions"]
    prompted_by = data["prompted_by"]
    obs_map = data["observations"]
    outputs = data["outputs"]
    targets = data["targets"]

    # Index executions by ID for quick lookup
    exec_by_id = {e["id"]: e for e in execs}
    path_execs = [exec_by_id[eid] for eid in path_ids if eid in exec_by_id]

    lines = ["# Attack path\n"]
    # Chain summary: step numbers with arrows
    chain = " → ".join(f"`{e['id']}`" for e in path_execs)
    lines.append(f"**Chain:** {chain}\n")

    for step, e in enumerate(path_execs, 1):
        ex_id = e["id"]
        argv = e.get("argv", [])
        cmd = " ".join(argv) if argv else "(no command)"
        status = e.get("status", "?")
        exit_code = e.get("exit_code")
        purpose = e.get("purpose", "")
        because = e.get("because", "")
        target_id = e.get("target_id")

        target_label = ""
        if target_id and target_id in targets:
            t = targets[target_id]
            target_label = f" on {t.get('name', target_id)} (`{t.get('address', '?')}`)"

        lines.append(f"### Step {step}: `{ex_id}`{target_label}\n")

        if purpose:
            lines.append(f"**Purpose:** {purpose}\n")

        if because:
            lines.append(f"**Because:** {because}\n")

        refs = prompted_by.get(ex_id, [])
        if refs:
            ref_parts = []
            for ref in refs:
                if ref in obs_map:
                    obs = obs_map[ref]
                    ref_parts.append(f"- `{ref}` — {obs['statement']}")
                else:
                    ref_parts.append(f"- `{ref}`")
            lines.append("**Prompted by:**\n" + "\n".join(ref_parts) + "\n")

        lines.append(f"**Command:**\n```\n{cmd}\n```\n")
        lines.append(f"**Status:** {status}")
        if exit_code is not None:
            lines[-1] += f" (exit {exit_code})"
        lines.append("")

        out = outputs.get(ex_id, {})
        if out.get("stdout"):
            lines.append("**stdout:**\n```\n" + out["stdout"].rstrip() + "\n```\n")
        if out.get("stderr"):
            lines.append("**stderr:**\n```\n" + out["stderr"].rstrip() + "\n```\n")

        lines.append("---\n")

    return "\n".join(lines)


@handler("report.trail")
async def report_trail(ctx: StepContext):
    """Deterministic decision-trail report: critical path first, then full trail."""
    data = ctx.trail_data()
    path_ids = _extract_critical_path(data)
    total = len(data["executions"])
    sections = []
    # Critical path — the causal chain (noise removed)
    if path_ids:
        sections.append(_render_path(data, path_ids))
        if len(path_ids) < total:
            sections.append(f"\n*{len(path_ids)} of {total} steps on the critical path; "
                            f"{total - len(path_ids)} dead-end steps omitted above.*\n")
    # Full trail — everything, for completeness
    sections.append(_render_trail(data))
    body = "\n\n".join(sections)
    findings = ctx.observations.query(kind="finding", statuses=("validated", "observed", "candidate"))
    art = ctx.write_report(body, [f["id"] for f in findings], model_output=False)
    return Done({
        "report_artifact": art,
        "executions": total,
        "critical_path": len(path_ids),
    })
