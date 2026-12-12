import asyncio
import json
import tomllib

import claude_agent_sdk
import pytest
from conftest import WorkspaceCase, make_case, run, scope

from petai.bootstrap import build_scheduler
from petai.cli import main
from petai.config import Config, ProviderConfig
from petai.models import ModelResponse, ReasonJob, TaskSpec, TaskState
from petai.observe import metrics
from petai.providers import build_providers
from petai.providers.fake import FakeProvider
from petai.router import ModelRouter, Route
from petai.workspace import Workspace, initialize_workspace, open_workspace

WORKLOADS = ["agent.investigate", "review.finding", "report.draft", "custom.reasoning"]


def test_generated_config_matches_runtime_defaults():
    config = Config.model_validate(tomllib.loads(Config().to_toml()))
    assert config == Config()
    assert set(config.providers) == {"claude"}
    assert config.providers["claude"].model == "claude-opus-4-6"


@pytest.mark.parametrize("task_type", WORKLOADS)
@pytest.mark.parametrize("blocked_by", ["slots", "pause", "unavailable"])
def test_reasoning_waits_for_claude(tmp_path, task_type, blocked_by):
    config = Config()
    config.providers["claude"].slots = 1
    # A registered test adapter must never become an automatic fallback.
    config.providers["fake"] = ProviderConfig(model="fake")
    rt = WorkspaceCase(tmp_path, config, {"claude": FakeProvider(), "fake": FakeProvider()})
    eid = rt.create_engagement("test", scope())
    tid = rt.tasks.create(eid, TaskSpec(type=task_type, objective="test routing"))
    rt.tasks.transition(tid, TaskState.READY, pending_job=ReasonJob(instruction="test").model_dump())
    grant = None
    if blocked_by == "slots":
        grant = rt.governor.acquire_reasoning(None, "claude")
    elif blocked_by == "pause":
        rt.provider_state.pause_provider("claude", 60, "test pause")
    else:
        rt.router.available.remove("claude")

    assert rt.governor.can_reason(None, "fake")[0]
    sched = rt.scheduler()
    assert sched.select() is None
    assert rt.tasks.get(tid)["state"] == "ready"

    if blocked_by == "slots":
        rt.governor.release(grant)
    elif blocked_by == "pause":
        rt.provider_state.resume_provider("claude")
    else:
        rt.router.available.add("claude")
    plan = sched.select()
    assert (plan.route.provider, plan.route.model, plan.route.effort) == (
        "claude",
        "claude-opus-4-6",
        config.providers["claude"].effort,
    )
    rt.close()


def test_router_uses_scalar_model_configuration():
    config = Config(providers={"claude": ProviderConfig(model="configured-model", effort="max")})
    (route,) = ModelRouter(config, {"claude"}).candidates()
    assert (route.provider, route.model, route.effort) == ("claude", "configured-model", "max")


def test_retired_provider_pause_does_not_keep_scheduler_waiting(tmp_path):
    rt = WorkspaceCase(tmp_path, Config(), build_providers(["claude"]))
    eid = rt.create_engagement("test", scope())
    tid = rt.tasks.create(eid, TaskSpec(type="agent.investigate", objective="Pending work"))
    rt.tasks.transition(tid, TaskState.READY, pending_job=ReasonJob(instruction="test").model_dump())
    rt.provider_state.pause_provider("retired-provider", 60, "old allowance exhausted")
    sched = rt.scheduler()
    assert not sched._worth_waiting(600)
    rt.provider_state.pause_provider("claude", 60, "current allowance exhausted")
    assert sched._worth_waiting(600)
    rt.close()


def test_investigation_review_report_through_claude_adapter(tmp_path, monkeypatch):
    claude_options = []
    report_text = "# Assessment report\n\nEvidence reviewed."
    config = Config()
    rt = WorkspaceCase(tmp_path, config, build_providers(["claude"]))
    eid = rt.create_engagement("test", scope())
    artifact = rt.artifacts.put("Test finding evidence\n", type="command_output", engagement_id=eid)
    finding = {
        "observations": [
            {
                "statement": "Test finding",
                "kind": "finding",
                "evidence": [{"artifact_id": artifact, "lines": [1, 1]}],
            }
        ],
        "next_action": {"type": "done"},
    }

    async def query(*, prompt, options):
        assert "## Context (JSON)" in prompt
        claude_options.append(options)
        structured = None
        if options.output_format:
            properties = options.output_format["schema"]["properties"]
            structured = (
                finding
                if "observations" in properties
                else {"verdict": "validated", "rationale": "Supported by evidence"}
            )
        yield claude_agent_sdk.ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id=f"test-session-{len(claude_options)}",
            structured_output=structured,
            result=report_text if structured is None else None,
            usage={"input_tokens": 10, "output_tokens": 20},
        )

    monkeypatch.setattr(claude_agent_sdk, "query", query)
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "low")

    investigation = rt.tasks.create(
        eid, TaskSpec(type="agent.investigate", objective="Investigate", context_refs=[artifact])
    )
    run(rt)
    assert rt.tasks.get(investigation)["state"] == "completed"

    (obs,) = rt.knowledge.query(eid, kind="finding")
    review = rt.tasks.create(
        eid,
        TaskSpec(type="review.finding", objective="Review", params={"observation_id": obs["id"]}),
    )
    report = rt.tasks.create(
        eid,
        TaskSpec(
            type="report.draft",
            objective="Report",
            dependencies=[review],
            params={"validated_only": True},
        ),
    )
    run(rt)
    assert rt.tasks.get(review)["state"] == rt.tasks.get(report)["state"] == "completed"
    assert rt.knowledge.get(obs["id"])["status"] == "validated"
    assert rt.artifacts.read_text(rt.tasks.get(report)["result"]["report_artifact"]) == report_text
    assert len(claude_options) == 3
    for options in claude_options:
        assert (options.model, options.effort) == ("claude-opus-4-6", config.providers["claude"].effort)
        assert options.thinking == {"type": "adaptive"}
        assert options.env["CLAUDE_CODE_EFFORT_LEVEL"] == config.providers["claude"].effort
        assert options.tools == []
        assert options.resume is None
    assert claude_options[0].output_format["type"] == "json_schema"
    assert claude_options[1].output_format["type"] == "json_schema"
    assert claude_options[2].output_format is None

    for tid in [investigation, review, report]:
        (event,) = [e for e in rt.explain(tid) if e["kind"] == "invocation.finished"]
        assert (event["model"], event["effort"]) == ("claude-opus-4-6", config.providers["claude"].effort)
        row = rt.db.one("SELECT context_artifact FROM invocations WHERE task_id=?", (tid,))
        context = json.loads(rt.artifacts.read_text(row["context_artifact"]))
        assert (context["model"], context["effort"]) == ("claude-opus-4-6", config.providers["claude"].effort)
    assert metrics(rt.db)["invocations"]["by_model"] == {"claude-opus-4-6": 3}
    rt.close()


def test_fake_cli_overrides_shared_model(tmp_path, monkeypatch):
    calls = []

    async def invoke(_self, request):
        calls.append(request)
        return ModelResponse(text=json.dumps({"observations": [], "next_action": {"type": "done"}}))

    monkeypatch.setattr(FakeProvider, "invoke", invoke)
    initialize_workspace(tmp_path)
    rt = WorkspaceCase(tmp_path)
    eid = rt.create_engagement("test", scope())
    tid = rt.tasks.create(eid, TaskSpec(type="agent.investigate", objective="Dry run"))
    rt.close()

    main(["--home", str(tmp_path), "run", "--fake"])
    rt = WorkspaceCase(tmp_path)
    assert rt.tasks.get(tid)["state"] == "completed"
    assert len(calls) == 1 and calls[0].model == "fake"
    rt.close()


def test_reasoning_runner_uses_supplied_route_and_leaves_transitions_to_coordinator(tmp_path):
    fake = FakeProvider()
    case = WorkspaceCase(tmp_path, Config(), {"fake": fake})
    eid = case.create_engagement("test", scope())
    tid = case.tasks.create(eid, TaskSpec(type="test.think", objective="test"))
    runner = case.scheduler().jobs.reasoning
    route = Route("fake", "chosen-at-admission", "max")

    async def scenario():
        async with runner.session():
            return await runner.run(case.tasks.get(tid), ReasonJob(instruction="test"), route)

    result = asyncio.run(scenario())
    assert result.error is None
    assert (fake.calls[0].model, fake.calls[0].effort) == (route.model, route.effort)
    assert case.tasks.get(tid)["state"] == "pending"
    assert case.tasks.get(tid)["usage"]["invocations"] == 0
    invocation = case.db.one("SELECT * FROM invocations WHERE id=?", (result.invocation_id,))
    assert invocation["model"] == route.model


def test_bootstrap_registers_fallback_provider(tmp_path):
    home = tmp_path / "workspace"
    initialize_workspace(home)
    config = Config(
        provider="claude",
        providers={
            "claude": ProviderConfig(fallback="openai"),
            "openai": ProviderConfig(model="fallback-model"),
        },
    )
    with open_workspace(home) as ws:
        scheduler = build_scheduler(Workspace(ws.home, ws.db, config))

    assert scheduler.router.available == {"claude", "openai"}
    routes = scheduler.router.candidates()
    assert [(route.provider, route.model) for route in routes] == [
        ("claude", "claude-opus-4-6"),
        ("openai", "fallback-model"),
    ]


def test_default_fake_investigation_completes(tmp_path):
    rt, _ = make_case(tmp_path)
    eid = rt.create_engagement("test", scope())
    task_id = rt.tasks.create(eid, TaskSpec(type="agent.investigate", objective="dry run"))

    run(rt)

    task = rt.tasks.get(task_id)
    assert task["state"] == "completed"
    assert task["result"] == {"summary": "Dry run complete"}


def test_default_fake_review_does_not_validate(tmp_path):
    rt, _ = make_case(tmp_path)
    eid = rt.create_engagement("test", scope())
    artifact = rt.artifacts.put("evidence\n", type="command_output", engagement_id=eid)
    observation = rt.knowledge.add_observation(
        engagement_id=eid,
        kind="finding",
        statement="Dry-run finding",
        evidence=[{"artifact_id": artifact, "lines": [1, 1]}],
    )
    task_id = rt.tasks.create(
        eid,
        TaskSpec(type="review.finding", objective="dry-run review", params={"observation_id": observation}),
    )

    run(rt)

    task = rt.tasks.get(task_id)
    assert task["state"] == "completed"
    assert task["result"]["verdict"] == "uncertain"
    assert rt.knowledge.get(observation)["status"] == "candidate"
    assert rt.tasks.children(task_id) == []
