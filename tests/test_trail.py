"""Tests for the decision-trail feature: ``because`` / ``prompted_by`` on
executions, validation of prompted_by references, the ``report.trail``
renderer, and the Alembic migration."""

import asyncio
import time

from conftest import make_case, scope

from petai.handlers import REGISTRY, Done
from petai.handlers.builtin import _extract_critical_path, _render_path, _render_trail, _validate_refs
from petai.handlers.runner import HandlerRunner
from petai.models import ExecJob, TaskSpec
from petai.orm import Execution

# ---------------------------------------------------------------------------
# because + prompted_by on ExecJob
# ---------------------------------------------------------------------------


def test_exec_job_carries_because_and_prompted_by():
    job = ExecJob(argv=["echo", "hi"], purpose="test", because="found port 80", prompted_by=["OBS-0001"])
    assert job.because == "found port 80"
    assert job.prompted_by == ["OBS-0001"]


def test_exec_job_defaults():
    job = ExecJob(argv=["echo"], purpose="test")
    assert job.because is None
    assert job.prompted_by == []


# ---------------------------------------------------------------------------
# because column on Execution row
# ---------------------------------------------------------------------------


def test_because_stored_on_execution_row(tmp_path):
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    target = case.add_target(eid, "10.0.0.1")
    tid = case.tasks.create(eid, TaskSpec(type="test.noop", objective="test"))
    with case.db:
        ex_id = case.db.next_id("EXEC")
        case.db.session.add(
            Execution(
                id=ex_id,
                task_id=tid,
                engagement_id=eid,
                target_id=target,
                argv=["nmap", "10.0.0.1"],
                purpose="scan",
                because="initial recon of target",
                status="completed",
                created_at=time.time(),
            )
        )
    with case.db.read() as s:
        row = s.get(Execution, ex_id)
        assert row.because == "initial recon of target"


def test_because_nullable(tmp_path):
    """Pre-existing and deterministic executions have because=NULL."""
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    tid = case.tasks.create(eid, TaskSpec(type="test.noop", objective="test"))
    with case.db:
        ex_id = case.db.next_id("EXEC")
        case.db.session.add(
            Execution(
                id=ex_id,
                task_id=tid,
                engagement_id=eid,
                argv=["nmap"],
                purpose="scan",
                status="completed",
                created_at=time.time(),
            )
        )
    with case.db.read() as s:
        assert s.get(Execution, ex_id).because is None


# ---------------------------------------------------------------------------
# prompted_by edge type
# ---------------------------------------------------------------------------


def test_prompted_by_edge_accepted(tmp_path):
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    # Create an execution node and an observation node
    case.artifacts.add_node("EXEC-0001", "execution", eid, {"argv": ["echo"]})
    obs_id = case.knowledge.add_observation(engagement_id=eid, statement="port 80 open", kind="service")
    # Link
    case.artifacts.link("EXEC-0001", obs_id, "prompted_by")
    edges = case.artifacts.edges_from("EXEC-0001", "prompted_by")
    assert len(edges) == 1
    assert edges[0][0] == obs_id


def test_prompted_by_multiple_refs(tmp_path):
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    case.artifacts.add_node("EXEC-0002", "execution", eid, {"argv": ["feroxbuster"]})
    obs1 = case.knowledge.add_observation(engagement_id=eid, statement="port 8080 found", kind="service")
    obs2 = case.knowledge.add_observation(engagement_id=eid, statement="no SIEM alerts", kind="fact")
    case.artifacts.link("EXEC-0002", obs1, "prompted_by")
    case.artifacts.link("EXEC-0002", obs2, "prompted_by")
    edges = case.artifacts.edges_from("EXEC-0002", "prompted_by")
    assert len(edges) == 2
    assert {e[0] for e in edges} == {obs1, obs2}


# ---------------------------------------------------------------------------
# _validate_refs
# ---------------------------------------------------------------------------


def test_validate_refs_accepts_real_nodes(tmp_path, monkeypatch):
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    target = case.add_target(eid, "10.0.0.1")
    obs_id = case.knowledge.add_observation(engagement_id=eid, statement="test", kind="fact")
    case.artifacts.add_node("EXEC-0001", "execution", eid, {"argv": []})
    tid = case.tasks.create(eid, TaskSpec(type="test.validate_refs", objective="test", target_id=target))

    async def handler(ctx):
        bad = _validate_refs(ctx, [obs_id, "EXEC-0001"])
        return Done({"bad": bad})

    monkeypatch.setitem(REGISTRY, "test.validate_refs", handler)
    runner = HandlerRunner(case.db, case.tasks, case.artifacts, case.knowledge)
    result = asyncio.run(runner.run(case.tasks.get(tid))).outcome.result
    assert result["bad"] == []


def test_validate_refs_rejects_nonexistent(tmp_path, monkeypatch):
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    target = case.add_target(eid, "10.0.0.1")
    tid = case.tasks.create(eid, TaskSpec(type="test.validate_refs2", objective="test", target_id=target))

    async def handler(ctx):
        bad = _validate_refs(ctx, ["OBS-9999", "EXEC-9999"])
        return Done({"bad": bad})

    monkeypatch.setitem(REGISTRY, "test.validate_refs2", handler)
    runner = HandlerRunner(case.db, case.tasks, case.artifacts, case.knowledge)
    result = asyncio.run(runner.run(case.tasks.get(tid))).outcome.result
    assert set(result["bad"]) == {"OBS-9999", "EXEC-9999"}


def test_validate_refs_rejects_artifact_nodes(tmp_path, monkeypatch):
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    target = case.add_target(eid, "10.0.0.1")
    # Create an artifact node — valid node, but wrong type for prompted_by.
    case.artifacts.add_node("ART-0001", "artifact", eid, {"kind": "stdout"})
    # Also create a valid execution for comparison.
    case.artifacts.add_node("EXEC-0001", "execution", eid, {"argv": []})
    tid = case.tasks.create(eid, TaskSpec(type="test.validate_refs3", objective="test", target_id=target))

    async def handler(ctx):
        bad = _validate_refs(ctx, ["ART-0001", "EXEC-0001"])
        return Done({"bad": bad})

    monkeypatch.setitem(REGISTRY, "test.validate_refs3", handler)
    runner = HandlerRunner(case.db, case.tasks, case.artifacts, case.knowledge)
    result = asyncio.run(runner.run(case.tasks.get(tid))).outcome.result
    # ART-0001 should be rejected (wrong type), EXEC-0001 accepted.
    assert result["bad"] == ["ART-0001"]


# ---------------------------------------------------------------------------
# _render_trail
# ---------------------------------------------------------------------------


def test_render_trail_empty():
    data = {
        "executions": [],
        "prompted_by": {},
        "observations": {},
        "outputs": {},
        "targets": {},
    }
    md = _render_trail(data)
    assert "No executions recorded" in md


def test_render_trail_full_output():
    """The trail includes full stdout/stderr, not excerpts."""
    big_output = "PORT   STATE SERVICE\n80/tcp open  http\n" * 50  # plenty of lines
    data = {
        "executions": [
            {
                "id": "EXEC-0001",
                "task_id": "TASK-0001",
                "engagement_id": "ENG-0001",
                "target_id": "TGT-0001",
                "argv": ["nmap", "-sV", "10.0.0.1"],
                "purpose": "Enumerate services",
                "because": "initial recon",
                "status": "completed",
                "exit_code": 0,
                "stdout_artifact": "ART-0001",
                "created_at": 1000.0,
            },
        ],
        "prompted_by": {},
        "observations": {},
        "outputs": {"EXEC-0001": {"stdout": big_output}},
        "targets": {"TGT-0001": {"name": "web-server", "address": "10.0.0.1"}},
    }
    md = _render_trail(data)
    assert "initial recon" in md
    assert "nmap -sV 10.0.0.1" in md
    assert big_output.rstrip() in md  # FULL output, not truncated
    assert "web-server" in md
    assert "`10.0.0.1`" in md


def test_render_trail_prompted_by_links():
    data = {
        "executions": [
            {
                "id": "EXEC-0001",
                "target_id": None,
                "argv": ["nmap", "10.0.0.1"],
                "purpose": "scan",
                "because": None,
                "status": "completed",
                "exit_code": 0,
                "created_at": 1000.0,
            },
            {
                "id": "EXEC-0002",
                "target_id": None,
                "argv": ["feroxbuster", "--rate-limit", "50", "-u", "http://10.0.0.1"],
                "purpose": "discover endpoints",
                "because": "nmap found port 80 and SIEM showed no alerts",
                "status": "completed",
                "exit_code": 0,
                "created_at": 2000.0,
            },
        ],
        "prompted_by": {
            "EXEC-0002": ["OBS-0001", "EXEC-0001"],
        },
        "observations": {
            "OBS-0001": {"id": "OBS-0001", "statement": "80/tcp open: http", "kind": "service"},
        },
        "outputs": {},
        "targets": {},
    }
    md = _render_trail(data)
    assert "nmap found port 80 and SIEM showed no alerts" in md
    assert "`OBS-0001` — 80/tcp open: http" in md
    assert "`EXEC-0001`" in md
    assert "Step 1" in md
    assert "Step 2" in md


def test_render_trail_groups_by_target():
    data = {
        "executions": [
            {"id": "EXEC-0001", "target_id": "TGT-0001", "argv": ["nmap"], "purpose": "scan A",
             "because": None, "status": "completed", "exit_code": 0, "created_at": 1000.0},
            {"id": "EXEC-0002", "target_id": "TGT-0002", "argv": ["nmap"], "purpose": "scan B",
             "because": None, "status": "completed", "exit_code": 0, "created_at": 2000.0},
        ],
        "prompted_by": {},
        "observations": {},
        "outputs": {},
        "targets": {
            "TGT-0001": {"name": "web", "address": "10.0.0.1"},
            "TGT-0002": {"name": "siem", "address": "10.0.0.2"},
        },
    }
    md = _render_trail(data)
    assert "## web (`10.0.0.1`)" in md
    assert "## siem (`10.0.0.2`)" in md


# ---------------------------------------------------------------------------
# report.trail handler (end-to-end)
# ---------------------------------------------------------------------------


def test_report_trail_produces_artifact(tmp_path):
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    target = case.add_target(eid, "10.0.0.1")
    tid = case.tasks.create(eid, TaskSpec(type="test.noop", objective="test"))
    # Plant an execution with because and prompted_by
    obs_id = case.knowledge.add_observation(
        engagement_id=eid, target_id=target, statement="80/tcp open: http", kind="service"
    )
    with case.db:
        ex_id = case.db.next_id("EXEC")
        case.db.session.add(
            Execution(
                id=ex_id,
                task_id=tid,
                engagement_id=eid,
                target_id=target,
                argv=["feroxbuster", "-u", "http://10.0.0.1"],
                purpose="discover endpoints",
                because="nmap showed port 80 open",
                status="completed",
                exit_code=0,
                created_at=time.time(),
            )
        )
        meta = {"argv": ["feroxbuster"], "because": "nmap showed port 80 open"}
        case.artifacts.add_node(ex_id, "execution", eid, meta)
        case.artifacts.link(ex_id, obs_id, "prompted_by")
        stdout_art = case.artifacts.put(
            "/api/chat\n/api/admin\n",
            type="command_output",
            engagement_id=eid,
            producer_id=ex_id,
        )
        case.db.session.get(Execution, ex_id).stdout_artifact = stdout_art
    # Create the trail report task
    trail_task = case.tasks.create(eid, TaskSpec(type="report.trail", objective="trail"))
    runner = HandlerRunner(case.db, case.tasks, case.artifacts, case.knowledge)
    result = asyncio.run(runner.run(case.tasks.get(trail_task)))
    assert isinstance(result.outcome, Done)
    art_id = result.outcome.result["report_artifact"]
    assert result.outcome.result["executions"] == 1
    assert result.outcome.result["critical_path"] == 1
    md = case.artifacts.read_text(art_id)
    assert "nmap showed port 80 open" in md
    assert "/api/chat" in md
    assert "/api/admin" in md
    assert "feroxbuster" in md
    assert "# Attack path" in md
    assert "# Decision trail" in md


# ---------------------------------------------------------------------------
# critical-path extractor
# ---------------------------------------------------------------------------


def test_critical_path_empty():
    data = {"executions": [], "prompted_by": {}, "obs_to_exec": {}}
    assert _extract_critical_path(data) == []


def test_critical_path_single_exec():
    """A single execution is its own critical path."""
    data = {
        "executions": [{"id": "EXEC-0001"}],
        "prompted_by": {},
        "obs_to_exec": {},
    }
    assert _extract_critical_path(data) == ["EXEC-0001"]


def test_critical_path_linear_chain():
    """A -> B -> C: prompted_by links from C back to A. All three on path."""
    data = {
        "executions": [
            {"id": "EXEC-A"},
            {"id": "EXEC-B"},
            {"id": "EXEC-C"},
        ],
        "prompted_by": {
            "EXEC-B": ["EXEC-A"],
            "EXEC-C": ["EXEC-B"],
        },
        "obs_to_exec": {},
    }
    assert _extract_critical_path(data) == ["EXEC-A", "EXEC-B", "EXEC-C"]


def test_critical_path_excludes_dead_end():
    """A -> B -> C, but D is a dead end (not prompted by anything on the path)."""
    data = {
        "executions": [
            {"id": "EXEC-A"},
            {"id": "EXEC-B"},
            {"id": "EXEC-D"},  # dead end
            {"id": "EXEC-C"},
        ],
        "prompted_by": {
            "EXEC-B": ["EXEC-A"],
            "EXEC-C": ["EXEC-B"],
            # EXEC-D has no prompted_by, and nothing prompts it
        },
        "obs_to_exec": {},
    }
    path = _extract_critical_path(data)
    assert "EXEC-D" not in path
    assert path == ["EXEC-A", "EXEC-B", "EXEC-C"]


def test_critical_path_via_observation():
    """A produces OBS-X, B was prompted_by OBS-X. obs_to_exec bridges the gap."""
    data = {
        "executions": [
            {"id": "EXEC-A"},
            {"id": "EXEC-B"},
        ],
        "prompted_by": {
            "EXEC-B": ["OBS-001"],
        },
        "obs_to_exec": {"OBS-001": {"EXEC-A"}},
    }
    assert _extract_critical_path(data) == ["EXEC-A", "EXEC-B"]


def test_critical_path_with_dead_end_via_observation():
    """A produces OBS-X, C prompted by OBS-X. B is a dead end."""
    data = {
        "executions": [
            {"id": "EXEC-A"},
            {"id": "EXEC-B"},  # dead end — no one references it
            {"id": "EXEC-C"},
        ],
        "prompted_by": {
            "EXEC-C": ["OBS-001"],
        },
        "obs_to_exec": {"OBS-001": {"EXEC-A"}},
    }
    path = _extract_critical_path(data)
    assert path == ["EXEC-A", "EXEC-C"]
    assert "EXEC-B" not in path


def test_render_path_shows_chain_and_steps():
    data = {
        "executions": [
            {"id": "EXEC-A", "argv": ["nmap", "10.0.0.1"], "purpose": "port scan",
             "because": None, "status": "completed", "exit_code": 0, "target_id": None},
            {"id": "EXEC-B", "argv": ["curl", "http://10.0.0.1"], "purpose": "fetch page",
             "because": "nmap found port 80", "status": "completed", "exit_code": 0,
             "target_id": None},
        ],
        "prompted_by": {"EXEC-B": ["EXEC-A"]},
        "observations": {},
        "obs_to_exec": {},
        "outputs": {},
        "targets": {},
    }
    md = _render_path(data, ["EXEC-A", "EXEC-B"])
    assert "# Attack path" in md
    assert "`EXEC-A` → `EXEC-B`" in md
    assert "nmap found port 80" in md
    assert "Step 1" in md
    assert "Step 2" in md


# ---------------------------------------------------------------------------
# migration
# ---------------------------------------------------------------------------


def test_critical_path_goal_is_longest_chain():
    """The goal is the exec with the longest backward chain, not the last chronologically."""
    data = {
        "executions": [
            {"id": "EXEC-A"},
            {"id": "EXEC-B"},
            {"id": "EXEC-C"},  # goal: A -> B -> C (chain of 3)
            {"id": "EXEC-D"},  # dead end, last chronologically
        ],
        "prompted_by": {
            "EXEC-B": ["EXEC-A"],
            "EXEC-C": ["EXEC-B"],
            # EXEC-D has no prompted_by
        },
        "obs_to_exec": {},
    }
    path = _extract_critical_path(data)
    assert path == ["EXEC-A", "EXEC-B", "EXEC-C"]
    assert "EXEC-D" not in path


def test_critical_path_multi_producer_observation():
    """An observation with multiple producer executions — all should be on the path."""
    data = {
        "executions": [
            {"id": "EXEC-A"},
            {"id": "EXEC-B"},
            {"id": "EXEC-C"},
        ],
        "prompted_by": {
            "EXEC-C": ["OBS-001"],
        },
        "obs_to_exec": {"OBS-001": {"EXEC-A", "EXEC-B"}},
    }
    path = _extract_critical_path(data)
    assert "EXEC-A" in path
    assert "EXEC-B" in path
    assert "EXEC-C" in path


def test_orphaned_observation_fallback(tmp_path):
    """An observation with no supports/contradicts edges gets a fallback via task lineage."""
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    target = case.add_target(eid, "10.0.0.1")
    tid = case.tasks.create(eid, TaskSpec(type="test.noop", objective="test"))
    # Create an execution on that task
    with case.db:
        ex_id = case.db.next_id("EXEC")
        case.db.session.add(
            Execution(
                id=ex_id,
                task_id=tid,
                engagement_id=eid,
                target_id=target,
                argv=["nmap", "10.0.0.1"],
                purpose="scan",
                status="completed",
                created_at=time.time(),
            )
        )
        case.artifacts.add_node(ex_id, "execution", eid, {"argv": ["nmap"]})
    # Create an orphaned observation (no evidence -> no supports edges)
    obs_id = case.knowledge.add_observation(
        engagement_id=eid,
        task_id=tid,
        target_id=target,
        statement="port 80 open",
        kind="service",
    )
    # Create a second execution prompted by the orphaned observation
    with case.db:
        ex_id2 = case.db.next_id("EXEC")
        case.db.session.add(
            Execution(
                id=ex_id2,
                task_id=tid,
                engagement_id=eid,
                target_id=target,
                argv=["curl", "http://10.0.0.1"],
                purpose="check web",
                because="saw port 80",
                status="completed",
                created_at=time.time(),
            )
        )
        case.artifacts.add_node(ex_id2, "execution", eid, {"argv": ["curl"]})
        case.artifacts.link(ex_id2, obs_id, "prompted_by")
    # Run the trail report — critical path should include BOTH execs
    trail_task = case.tasks.create(eid, TaskSpec(type="report.trail", objective="trail"))
    runner = HandlerRunner(case.db, case.tasks, case.artifacts, case.knowledge)
    result = asyncio.run(runner.run(case.tasks.get(trail_task)))
    assert isinstance(result.outcome, Done)
    assert result.outcome.result["critical_path"] == 2


def test_migration_0003_adds_because_column(tmp_path):
    """Verify the ORM model and migration agree: a fresh workspace has the column."""
    case, _ = make_case(tmp_path)
    eid = case.create_engagement("test", scope())
    tid = case.tasks.create(eid, TaskSpec(type="test.noop", objective="test"))
    with case.db:
        ex_id = case.db.next_id("EXEC")
        case.db.session.add(
            Execution(
                id=ex_id,
                task_id=tid,
                engagement_id=eid,
                argv=["echo"],
                purpose="test",
                because="migration check",
                status="completed",
                created_at=time.time(),
            )
        )
    with case.db.read() as s:
        row = s.get(Execution, ex_id)
        assert row.because == "migration check"
