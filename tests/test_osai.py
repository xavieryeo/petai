import time

from conftest import WorkspaceCase, make_case, run, scope

from petai.config import Config
from petai.context import ContextResolver
from petai.models import TaskSpec
from petai.orm import Execution


def add_execution(rt, task_id, engagement_id, target_id, argv, stdout="ok\n", stderr=""):
    stdout_artifact = rt.artifacts.put(stdout, type="command_output", engagement_id=engagement_id)
    stderr_artifact = rt.artifacts.put(stderr, type="command_output", engagement_id=engagement_id) if stderr else None
    execution_id = rt.db.next_id("EXEC")
    with rt.db:
        rt.db.session.add(
            Execution(
                id=execution_id,
                task_id=task_id,
                engagement_id=engagement_id,
                target_id=target_id,
                argv=argv,
                purpose="test evidence",
                status="completed",
                exit_code=0,
                stdout_artifact=stdout_artifact,
                stderr_artifact=stderr_artifact,
                created_at=time.time(),
            )
        )
        rt.artifacts.add_node(execution_id, "execution", engagement_id, {"argv": argv})
        rt.artifacts.link(task_id, execution_id, "performed")
    return stdout_artifact, stderr_artifact


def test_context_shares_access_and_bounds_stdout_and_stderr(tmp_path):
    config = Config()
    config.context.max_artifact_chars = 80
    config.context.max_total_output_chars = 160
    rt = WorkspaceCase(tmp_path, config, {})
    eid = rt.create_engagement("test", scope())
    first = rt.add_target(eid, "10.0.0.1")
    second = rt.add_target(eid, "10.0.0.2")
    rt.knowledge.add_observation(
        engagement_id=eid,
        target_id=first,
        kind="credential",
        statement="Use the discovered service credential",
        data={"secret_ref": "service-account"},
        status="observed",
    )
    rt.knowledge.add_observation(
        engagement_id=eid,
        target_id=first,
        kind="fact",
        statement="Unrelated target fact",
        status="observed",
    )
    task_id = rt.tasks.create(eid, TaskSpec(type="test.think", objective="second target", target_id=second))
    stdout_id, stderr_id = add_execution(rt, task_id, eid, second, ["scan", "10.0.0.2"], "A" * 100, "E" * 100)

    bundle = ContextResolver(rt.db, rt.artifacts, rt.knowledge, rt.config.context).build(
        rt.tasks.get(task_id), scope=rt.engagements.scope(eid).model_dump()
    )

    assert [item["kind"] for item in bundle["shared_observations"]] == ["credential"]
    assert bundle["shared_observations"][0]["target_id"] == first
    execution = bundle["recent_executions"][0]
    assert execution["stdout_artifact"] == stdout_id
    assert execution["stderr_artifact"] == stderr_id
    assert execution["stdout_truncated"] and execution["stderr_truncated"]
    assert "full output in ART-" in execution["stdout"]
    assert "full output in ART-" in execution["stderr"]
    assert set(bundle["supplied_artifact_ids"]) == {stdout_id, stderr_id}


def test_duplicate_successful_command_is_not_repeated(tmp_path):
    calls = []

    def responder(request):
        calls.append(request.prompt)
        if len(calls) <= 2:
            return {
                "observations": [],
                "next_action": {"type": "exec", "argv": ["echo", "10.0.0.9"], "purpose": "test"},
            }
        return {"observations": [], "next_action": {"type": "done", "summary": "finished"}}

    rt, _ = make_case(tmp_path, responder=responder)
    eid = rt.create_engagement("test", scope())
    target = rt.add_target(eid, "10.0.0.9")
    task_id = rt.tasks.create(eid, TaskSpec(type="agent.investigate", objective="test", target_id=target))

    run(rt)

    assert rt.tasks.get(task_id)["state"] == "completed"
    assert rt.db.one("SELECT COUNT(*) AS n FROM executions")["n"] == 1
    assert "duplicate_command" in calls[2]


def test_validation_generates_incremental_osai_report(tmp_path):
    def responder(request):
        assert "Independently assess" in request.prompt
        return {"verdict": "validated", "rationale": "Evidence is reproducible"}

    rt, _ = make_case(tmp_path, responder=responder)
    eid = rt.create_engagement("test", scope())
    target = rt.add_target(eid, "10.0.0.9")
    artifact = rt.artifacts.put("proof output\n", type="command_output", engagement_id=eid)
    finding = rt.knowledge.add_observation(
        engagement_id=eid,
        target_id=target,
        kind="finding",
        statement="RAG document crosses tenant boundary",
        data={
            "objective": "Demonstrate cross-tenant retrieval",
            "reproduction_steps": ["Insert marker", "Query as second tenant"],
            "screenshots": ["proof.png"],
            "proof_files": ["flag.txt"],
            "points": 15,
            "limitations": ["Lab only"],
            "code_sources": ["https://example.invalid/poc.py"],
            "modifications": ["Changed tenant ID"],
        },
        evidence=[{"artifact_id": artifact, "lines": [1, 1]}],
    )
    rt.knowledge.add_observation(
        engagement_id=eid,
        target_id=target,
        kind="finding",
        statement="Unproven claim",
        status="candidate",
    )
    review = rt.tasks.create(
        eid,
        TaskSpec(
            type="review.finding", objective="Review finding", target_id=target, params={"observation_id": finding}
        ),
    )
    add_execution(rt, review, eid, target, ["curl", "http://10.0.0.9/proof"], "proof output\n", "warning\n")

    run(rt)

    children = rt.tasks.children(review)
    assert len(children) == 1, [(t["type"], t["state"], t["error"]) for t in rt.tasks.list()]
    assert children[0]["type"] == "report.osai"
    assert children[0]["state"] == "completed"
    report = rt.artifacts.read_text(children[0]["result"]["report_artifact"])
    assert "RAG document crosses tenant boundary" in report
    assert "Demonstrate cross-tenant retrieval" in report
    assert "curl http://10.0.0.9/proof" in report
    assert "proof output" in report and "warning" in report
    assert "1. Insert marker" in report and "2. Query as second tenant" in report
    assert "flag.txt" in report and "15" in report
    assert "Changed tenant ID" in report
    assert "Unproven claim" not in report
    assert "Human review required" in report


def test_report_marks_missing_evidence(tmp_path):
    rt, _ = make_case(tmp_path)
    eid = rt.create_engagement("test", scope())
    target = rt.add_target(eid, "10.0.0.9")
    rt.knowledge.add_observation(
        engagement_id=eid,
        target_id=target,
        kind="finding",
        statement="Claim with incomplete evidence",
        data={},
        status="validated",
    )
    task = rt.tasks.create(eid, TaskSpec(type="report.osai", objective="Audit report"))

    run(rt)

    result = rt.tasks.get(task)["result"]
    report = rt.artifacts.read_text(result["report_artifact"])
    assert result["missing_items"] == 5
    assert "cited evidence" in report
    assert "numbered reproduction steps" in report
    assert "screenshots" in report
    assert "proof files" in report
    assert "limitations" in report


def test_report_includes_engagement_level_findings(tmp_path):
    rt, _ = make_case(tmp_path)
    eid = rt.create_engagement("test", scope())
    rt.add_target(eid, "10.0.0.9")
    artifact = rt.artifacts.put("proof\n", type="command_output", engagement_id=eid)
    rt.knowledge.add_observation(
        engagement_id=eid,
        kind="finding",
        statement="Engagement-wide proof",
        data={
            "reproduction_steps": ["Reproduce"],
            "screenshots": ["proof.png"],
            "proof_files": ["flag.txt"],
            "limitations": [],
        },
        status="validated",
        evidence=[{"artifact_id": artifact, "lines": [1, 1]}],
    )
    task = rt.tasks.create(eid, TaskSpec(type="report.osai", objective="Audit report"))

    run(rt)

    report = rt.artifacts.read_text(rt.tasks.get(task)["result"]["report_artifact"])
    assert "Engagement-level" in report
    assert "Engagement-wide proof" in report
