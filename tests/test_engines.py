import json

import pytest
from conftest import make_case, run, scope

from petai.artifacts import EvidenceError
from petai.handlers import REGISTRY, builtin
from petai.handlers.builtin import parse_nmap
from petai.models import ExecJob, TaskSpec
from petai.policy import PolicyEngine
from petai.scheduler import _service_key


def test_policy_scope():
    p = PolicyEngine(scope(exclude=["10.0.0.5"], approval_required=["true"], denied_args=["--delete"]))
    assert p.host_in_scope("10.0.0.7")
    assert not p.host_in_scope("10.0.0.5")
    assert not p.host_in_scope("10.0.1.1")
    assert p.host_in_scope("app.lab.test")
    assert not p.host_in_scope("lab.test.evil.com")
    assert p.check_exec(["echo", "10.0.0.7"], target_address="10.0.0.7", now=0).allowed
    assert not p.check_exec(["echo", "10.0.0.7", "8.8.8.8"], target_address="10.0.0.7", now=0).allowed
    assert not p.check_exec(["echo", "http://evil.example.com/x"], target_address=None, now=0).allowed
    assert not p.check_exec(["curl", "10.0.0.7"], target_address=None, now=0).allowed
    assert not p.check_exec(["echo", "--delete"], target_address=None, now=0).allowed
    assert p.check_exec(["true"], target_address=None, now=0).needs_approval


def test_artifacts_dedup_and_evidence(tmp_path):
    rt, _ = make_case(tmp_path)
    eid = rt.create_engagement("e", scope())
    a1 = rt.artifacts.put("a\nb\nc\n", type="command_output", engagement_id=eid)
    a2 = rt.artifacts.put("a\nb\nc\n", type="command_output", engagement_id=eid)
    assert a1 != a2
    assert rt.db.one("SELECT COUNT(*) n FROM blobs")["n"] == 1
    obs = rt.knowledge.add_observation(
        engagement_id=eid, statement="b is present", evidence=[{"artifact_id": a1, "lines": [2, 2]}]
    )
    assert rt.knowledge.verify(obs) == []
    with pytest.raises(EvidenceError):
        rt.knowledge.add_observation(engagement_id=eid, statement="x", evidence=[{"artifact_id": a1, "lines": [2, 99]}])
    with pytest.raises(EvidenceError):
        rt.knowledge.add_observation(
            engagement_id=eid, statement="x", evidence=[{"artifact_id": "ART-9999", "lines": [1, 1]}]
        )
    v2 = rt.knowledge.add_observation(
        engagement_id=eid,
        statement="b is present (v2)",
        supersedes=obs,
        evidence=[{"artifact_id": a1, "lines": [2, 2]}],
    )
    assert rt.knowledge.get(obs)["status"] == "superseded"
    assert rt.knowledge.get(v2)["version"] == 2
    assert {n["id"] for n in rt.artifacts.lineage(v2)} >= {v2, a1}
    assert rt.artifacts.edges_from(v2, "supersedes") == [(obs, "supersedes")]


NMAP = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE nmaprun>
<nmaprun scanner="nmap">
<host><address addr="10.0.0.1" addrtype="ipv4"/>
<ports>
<port protocol="tcp" portid="22"><state state="open"/><service name="ssh" product="OpenSSH" version="9.6"/></port>
<port protocol="tcp" portid="80"><state state="open"/><service name="http" product="nginx"/></port>
<port protocol="tcp" portid="81"><state state="closed"/></port>
</ports></host></nmaprun>
"""


def test_parse_nmap():
    svcs = parse_nmap(NMAP)
    assert [(s["port"], s["label"], s["line"]) for s in svcs] == [(22, "ssh OpenSSH 9.6", 6), (80, "http nginx", 7)]


def test_investigate_loop_with_exec_and_evidence(tmp_path):
    def responder(req):
        ctx = json.loads(req.prompt.split("## Context (JSON)\n", 1)[1].split("\n\n## Response schema", 1)[0])
        if not ctx["recent_executions"]:
            return {
                "observations": [],
                "next_action": {"type": "exec", "argv": ["echo", "banner", "10.0.0.9"], "purpose": "grab banner"},
            }
        ex = ctx["recent_executions"][0]
        return {
            "observations": [
                {
                    "statement": "Echo printed a banner",
                    "kind": "fact",
                    "evidence": [{"artifact_id": ex["stdout_artifact"], "lines": [1, 1]}],
                },
                {
                    "statement": "Hallucinated",
                    "kind": "finding",
                    "evidence": [{"artifact_id": "ART-0999", "lines": [1, 1]}],
                },
            ],
            "next_action": {"type": "done", "summary": "done"},
        }

    rt, fake = make_case(tmp_path, responder=responder)
    eid = rt.create_engagement("e", scope())
    tgt = rt.add_target(eid, "10.0.0.9")
    t = rt.tasks.create(eid, TaskSpec(type="agent.investigate", objective="look", target_id=tgt))
    run(rt)
    task = rt.tasks.get(t)
    assert task["state"] == "completed", task
    obs = rt.knowledge.query(eid)
    assert [o["statement"] for o in obs] == ["Echo printed a banner"]
    assert task["checkpoint"]["rejected_observations"][0]["statement"] == "Hallucinated"
    # provenance: observation <- stdout artifact <- execution <- task
    lineage = {n["id"] for n in rt.artifacts.lineage(obs[0]["id"])}
    assert t in lineage
    assert rt.db.one("SELECT COUNT(*) n FROM invocations")["n"] == 2


def test_policy_denial_and_approval_gate(tmp_path):
    steps = []

    def responder(req):
        steps.append(req)
        if len(steps) == 1:
            return {"observations": [], "next_action": {"type": "exec", "argv": ["echo", "8.8.8.8"]}}
        if len(steps) == 2:
            assert "previous_action_denied" in req.prompt
            return {"observations": [], "next_action": {"type": "exec", "argv": ["true"]}}
        return {"observations": [], "next_action": {"type": "done"}}

    rt, _ = make_case(tmp_path, responder=responder)
    eid = rt.create_engagement("e", scope(approval_required=["true"]))
    t = rt.tasks.create(eid, TaskSpec(type="agent.investigate", objective="x"))
    run(rt)
    assert rt.tasks.get(t)["state"] == "waiting"
    ap = rt.db.one("SELECT id FROM approvals WHERE status='pending'")["id"]
    assert rt.db.one("SELECT COUNT(*) n FROM executions WHERE status='denied'")["n"] == 1
    rt.decide_approval(ap, True, actor="tester")
    run(rt)
    assert rt.tasks.get(t)["state"] == "completed"
    assert rt.db.one("SELECT status FROM executions WHERE argv='[\"true\"]'")["status"] == "completed"


def test_port_scan_spawns_triage(tmp_path, monkeypatch):
    rt, _ = make_case(tmp_path, responder=lambda r: {"observations": [], "next_action": {"type": "done"}})
    eid = rt.create_engagement("e", scope(allowed_tools=["cat"]))
    tgt = rt.add_target(eid, "10.0.0.1")
    xml = tmp_path / "scan.xml"
    xml.write_text(NMAP)

    async def fake_scan(ctx):
        if ctx.last is None:
            return ExecJob(argv=["cat", str(xml)], purpose="replay scan", idempotent=True)
        return await builtin.port_scan(ctx)

    monkeypatch.setitem(REGISTRY, "recon.port_scan", fake_scan)
    t = rt.tasks.create(eid, TaskSpec(type="recon.port_scan", objective="scan", target_id=tgt))
    r = rt.tasks.create(
        eid, TaskSpec(type="report.draft", objective="report", dependencies=[t], params={"use_model": False})
    )
    run(rt)
    assert rt.tasks.get(t)["state"] == "completed"
    kids = rt.tasks.children(t)
    assert len(kids) == 2 and all(k["state"] == "completed" for k in kids)
    assert len(rt.knowledge.query(eid, kind="service")) == 2
    report = rt.tasks.get(r)
    assert report["state"] == "completed"
    assert "ssh OpenSSH" in rt.artifacts.read_text(report["result"]["report_artifact"])


def test_governor_per_service_cap(tmp_path):
    rt, _ = make_case(tmp_path, processes_per_service=1, process_slots=4, processes_per_target=4)
    g = rt.governor
    svc = "TGT-0001:tcp/80"
    grant = g.acquire_process("TGT-0001", svc)
    assert not g.can_exec("TGT-0001", svc)[0]  # same host:port blocked
    assert g.can_exec("TGT-0001", "TGT-0001:tcp/443")[0]  # other service on same host ok
    assert g.can_exec("TGT-0002", None)[0]  # other host ok
    g.release(grant)
    assert g.can_exec("TGT-0001", svc)[0]


def test_service_key():
    assert _service_key({"target_id": "TGT-0001", "params": {"port": 80, "protocol": "tcp"}}) == "TGT-0001:tcp/80"
    assert _service_key({"target_id": "TGT-0001", "params": {"port": 53, "protocol": "udp"}}) == "TGT-0001:udp/53"
    assert _service_key({"target_id": "TGT-0001", "params": {"port": 80}}) == "TGT-0001:tcp/80"
    assert _service_key({"target_id": "TGT-0001", "params": {}}) is None
    assert _service_key({"target_id": None, "params": {"port": 80}}) is None
