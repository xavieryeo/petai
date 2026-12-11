import asyncio

import pytest
from conftest import make_case, scope

from petai.artifacts import EvidenceError
from petai.handlers import REGISTRY, Done
from petai.handlers.runner import HandlerRunner
from petai.models import TaskSpec
from petai.orm import Engagement


def test_handler_capabilities_bind_identity_and_restrict_cross_engagement_access(tmp_path, monkeypatch):
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    # A workspace holds one engagement, but handlers stay confined to theirs as defence
    # in depth, so the test plants a second engagement the product can no longer create.
    other = "ENG-9999"
    with case.db:
        case.db.session.add(Engagement(id=other, name="other", scope_json=scope().model_dump_json(), created_at=0.0))
    target = case.add_target(eid, "10.0.0.1")
    foreign_target = case.add_target(other, "10.0.0.2")
    foreign_artifact = case.artifacts.put("private", type="command_output", engagement_id=other)
    foreign_observation = case.knowledge.add_observation(engagement_id=other, statement="private")
    tid = case.tasks.create(eid, TaskSpec(type="test.capabilities", objective="test", target_id=target))

    async def handler(ctx):
        assert not hasattr(ctx, "rt") and not hasattr(ctx, "db")
        assert not hasattr(ctx.artifacts, "put") and not hasattr(ctx.artifacts, "db")
        # Editable task data cannot redirect trusted operations or state transitions.
        ctx.task["id"], ctx.task["engagement_id"] = "fake", other
        child = ctx.spawn(TaskSpec(type="test.noop", objective="child"))
        observation = ctx.observe("test note", kind="note", status="observed")
        with pytest.raises(ValueError, match=r"scope|engagement"):
            ctx.spawn(TaskSpec(type="test.noop", objective="foreign", target_id=foreign_target))
        with pytest.raises(ValueError, match="engagement"):
            ctx.spawn(TaskSpec(type="test.noop", objective="foreign", context_refs=[foreign_artifact]))
        with pytest.raises(EvidenceError, match="engagement"):
            ctx.artifacts.read_text(foreign_artifact)
        with pytest.raises(EvidenceError, match="engagement"):
            ctx.observations.set_status(foreign_observation, "validated", actor="test")
        with pytest.raises(EvidenceError, match="engagement"):
            ctx.write_report("test", [foreign_observation], model_output=False)
        return Done({"child": child, "observation": observation})

    monkeypatch.setitem(REGISTRY, "test.capabilities", handler)
    runner = HandlerRunner(case.db, case.tasks, case.artifacts, case.knowledge)
    result = asyncio.run(runner.run(case.tasks.get(tid))).outcome.result
    child = case.tasks.get(result["child"])
    observation = case.knowledge.get(result["observation"])
    assert (child["parent_id"], child["engagement_id"], child["target_id"]) == (tid, eid, target)
    assert (observation["task_id"], observation["engagement_id"], observation["target_id"]) == (tid, eid, target)


def test_child_submission_rechecks_current_target_scope(tmp_path, monkeypatch):
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    target = case.add_target(eid, "10.0.0.1")
    tid = case.tasks.create(eid, TaskSpec(type="test.scope", objective="test", target_id=target))
    case.engagements.update_scope(eid, scope(exclude=["10.0.0.1"]))

    async def handler(ctx):
        with pytest.raises(ValueError, match="scope"):
            ctx.spawn(TaskSpec(type="test.noop", objective="child"))
        return Done()

    monkeypatch.setitem(REGISTRY, "test.scope", handler)
    runner = HandlerRunner(case.db, case.tasks, case.artifacts, case.knowledge)
    asyncio.run(runner.run(case.tasks.get(tid)))
    assert case.tasks.children(tid) == []
