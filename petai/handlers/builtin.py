"""Built-in task types.

recon.port_scan   Run nmap, parse XML in Python, record services, spawn triage.
agent.investigate Model-driven loop: reason -> propose action -> policy -> exec -> reason ...
review.finding    Evidence review in a fresh Claude invocation.
report.draft      Evidence-backed report from validated knowledge.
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
                            params={
                                "port": svc["port"],
                                "protocol": svc["protocol"],
                                "max_depth": 1,
                                "skills": ctx.params.get("skills", []),
                                "provider": ctx.params.get("provider"),
                                "model": ctx.params.get("model"),
                            },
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
                    "kind": {
                        "type": "string",
                        "enum": [
                            "fact",
                            "service",
                            "finding",
                            "note",
                            "credential",
                            "access",
                            "route",
                            "chain",
                            "action",
                            "proof",
                        ],
                    },
                    "confidence": {"type": "number"},
                    "data": {"type": "object"},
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
                "objectives": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
                "revalidate": {"type": "boolean"},
            },
        },
    },
}

INVESTIGATE_INSTRUCTION = """Work towards the task objective.
1. Record new observations strictly supported by the numbered output in context
   (cite artifact_id and [first_line, last_line]). Use kind "finding" only for security-relevant issues.
2. Choose ONE next_action:
   - "exec": a single command as argv (no shell), naming only hosts in scope.
   - "spawn": list narrower sub-objectives for separate tasks (only if genuinely independent).
   - "done": the objective is met or cannot be advanced; give a short summary.
Prefer the least intrusive action that answers the question. Do not repeat a successful command; set revalidate=true only when repeating it is needed to reconfirm a result.
Use credential/access/route/chain/action/proof observations with structured data for cross-host state, secret references, access levels, and proof files."""


@handler("agent.investigate")
async def investigate(ctx: StepContext):
    cp, last = ctx.checkpoint, ctx.last
    feedback: dict[str, Any] = {}
    if last and last["kind"] == "reason":
        out = last["structured"] or {}
        rejected = []
        for o in out.get("observations", []):
            kind = o.get("kind", "fact")
            try:
                ctx.observe(
                    o["statement"],
                    kind=kind,
                    data=o.get("data"),
                    confidence=o.get("confidence"),
                    status="observed" if kind in {"credential", "access", "route", "chain", "proof"} else "candidate",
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
            argv = [str(a) for a in action["argv"]]
            duplicate = next(
                (
                    execution
                    for execution in ctx.executions(True)
                    if execution["status"] == "completed" and execution["exit_code"] == 0 and execution["argv"] == argv
                ),
                None,
            )
            if duplicate and not action.get("revalidate", False):
                feedback["duplicate_command"] = {
                    "argv": argv,
                    "execution_id": duplicate["id"],
                    "message": "This command already succeeded. Use its existing output or set revalidate=true with a reason.",
                }
            else:
                return ExecJob(
                    argv=argv,
                    purpose=action.get("purpose", "")[:300],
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
                            params={
                                "max_depth": ctx.params.get("max_depth", 2),
                                "skills": ctx.params.get("skills", []),
                                "provider": ctx.params.get("provider"),
                                "model": ctx.params.get("model"),
                            },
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
    obs = kb.get(obs_id)
    if ctx.last is None:
        problems = kb.verify(obs_id)
        if problems:
            kb.set_status(obs_id, "rejected", actor="runtime", reason="; ".join(problems))
            return Done({"verdict": "rejected", "rationale": "evidence integrity check failed"})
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
    if out["verdict"] == "validated" and ctx.params.get("auto_report", True):
        ctx.spawn(
            TaskSpec(
                type="report.osai",
                objective=f"Update OSAI report after validating {obs_id}",
                target_id=obs["target_id"],
                priority=ctx.task["priority"] - 5,
            )
        )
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
