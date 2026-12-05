"""petai command line."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

from .config import DEFAULT_TOML, Config, ProviderConfig
from .models import Budget, TaskSpec
from .observe import export_obsidian, metrics
from .policy import Scope
from .providers import build_providers
from .providers.fake import FakeProvider
from .router import ModelRouter
from .runtime import Runtime
from .scheduler import Scheduler


def _home(args) -> Path:
    return Path(args.home or os.environ.get("PETAI_HOME", "./engagement")).resolve()


def _rt(args, with_providers: bool = False):
    home = _home(args)
    if not (home / "state.db").exists() and args.cmd != "init":
        sys.exit(f"no workspace at {home}; run `petai init` first")
    config = Config.load(home / "petai.toml")
    providers = {}
    if with_providers:
        pc = config.providers.get(config.provider)
        names = [config.provider] if pc and pc.enabled else []
        providers = build_providers(names)
    return Runtime(home, config, providers)


def _engagement(rt, args) -> str:
    if getattr(args, "engagement", None):
        return args.engagement
    rows = rt.db.all("SELECT id FROM engagements ORDER BY created_at DESC LIMIT 1")
    if not rows:
        sys.exit("no engagement; run `petai engagement create`")
    return rows[0]["id"]


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def cmd_init(args):
    home = _home(args)
    home.mkdir(parents=True, exist_ok=True)
    cfg = home / "petai.toml"
    if not cfg.exists():
        cfg.write_text(DEFAULT_TOML)
    Runtime(home).close()
    print(f"initialised workspace {home}")


def cmd_engagement(args):
    rt = _rt(args)
    if args.action == "create":
        scope = Scope.model_validate(json.loads(Path(args.scope).read_text()))
        print(rt.create_engagement(args.name, scope))
    elif args.action == "scope":
        eid = _engagement(rt, args)
        if args.scope:
            rt.update_scope(eid, Scope.model_validate(json.loads(Path(args.scope).read_text())))
        _print(rt.scope(eid).model_dump())
    else:
        _print([dict(r) for r in rt.db.all("SELECT id, name, created_at FROM engagements")])


def cmd_target(args):
    rt = _rt(args)
    eid = _engagement(rt, args)
    if args.action == "add":
        print(rt.add_target(eid, args.address, args.name, args.weight))
    else:
        _print([dict(r) for r in rt.db.all("SELECT * FROM targets WHERE engagement_id=?", (eid,))])


def cmd_task(args):
    rt = _rt(args)
    eid = _engagement(rt, args)
    if args.action == "add":
        spec = TaskSpec(
            type=args.type,
            objective=args.objective or args.type,
            target_id=args.target,
            priority=args.priority,
            dependencies=args.depends or [],
            budget=Budget(
                max_invocations=args.max_invocations, max_executions=args.max_executions, deadline_s=args.deadline
            ),
            params=json.loads(args.params) if args.params else {},
            idempotency_key=args.key,
        )
        print(rt.tasks.create(eid, spec))
    elif args.action == "cancel":
        _print(rt.tasks.request_cancel(args.id))
    elif args.action == "show":
        _print(rt.tasks.get(args.id))
    else:
        for t in rt.tasks.list(engagement_id=eid):
            indent = "  " * t["depth"]
            print(
                f"{indent}{t['id']}  {t['state']:<11} p{t['priority']:<3} {t['type']:<18} "
                f"{t['target_id'] or '-':<9} {t['objective'][:70]}"
            )


def cmd_run(args):
    if args.fake:
        rt = _rt(args)
        rt.providers = {"fake": FakeProvider()}
        rt.config.provider = "fake"
        rt.config.providers["fake"] = ProviderConfig(model="fake")
        rt.router = ModelRouter(rt.config, {"fake"})
    else:
        rt = _rt(args, with_providers=True)
    summary = asyncio.run(Scheduler(rt).run(until_idle=not args.watch, max_seconds=args.max_seconds))
    _print(summary)


def cmd_approvals(args):
    rt = _rt(args)
    if args.action == "list":
        _print(
            [
                dict(r) | {"action": json.loads(r["action"])}
                for r in rt.db.all("SELECT * FROM approvals WHERE status='pending' ORDER BY created_at")
            ]
        )
    else:
        rt.decide_approval(args.id, args.action == "approve", actor=args.actor or os.environ.get("USER", "human"))
        print(f"{args.id} {args.action}d")


def cmd_obs(args):
    rt = _rt(args)
    eid = _engagement(rt, args)
    if args.action == "list":
        for o in rt.knowledge.query(
            eid,
            kind=args.kind,
            statuses=tuple(args.status.split(",")) if args.status else ("candidate", "observed", "validated"),
        ):
            print(f"{o['id']}  {o['status']:<10} {o['kind']:<8} {o['target_id'] or '-':<9} {o['statement'][:100]}")
    elif args.action == "show":
        o = rt.knowledge.get(args.id)
        o["evidence"] = [
            e | {"excerpt": rt.artifacts.excerpt(e["artifact_id"], e["selector"])}
            for e in rt.knowledge.evidence_for(args.id)
        ]
        o["integrity_problems"] = rt.knowledge.verify(args.id)
        _print(o)
    elif args.action == "review":
        o = rt.knowledge.get(args.id)
        spec = TaskSpec(
            type="review.finding",
            objective=f"Evidence review of {args.id}",
            target_id=o["target_id"],
            priority=60,
            params={"observation_id": args.id},
            idempotency_key=f"review:{args.id}",
        )
        print(rt.tasks.create(eid, spec))
    elif args.action in ("validate", "reject"):
        rt.knowledge.set_status(
            args.id,
            "validated" if args.action == "validate" else "rejected",
            actor=f"human:{os.environ.get('USER', 'human')}",
            reason=args.reason or "",
        )


def cmd_explain(args):
    rt = _rt(args)
    for e in rt.explain(args.id):
        ts = time.strftime("%H:%M:%S", time.localtime(e.pop("ts")))
        e.pop("seq")
        kind = e.pop("kind")
        print(f"{ts}  {kind:<22} {json.dumps(e, default=str)}")


def cmd_lineage(args):
    rt = _rt(args)
    for n in rt.artifacts.lineage(args.id):
        row = rt.db.one("SELECT type, metadata FROM nodes WHERE id=?", (n["id"],))
        print(f"{'  ' * n['depth']}{n['id']}  {row['type'] if row else '?'}")


def cmd_metrics(args):
    _print(metrics(_rt(args)))


def cmd_export(args):
    rt = _rt(args)
    out = Path(args.out or _home(args) / "exports" / "obsidian")
    print(f"wrote {export_obsidian(rt, _engagement(rt, args), out)} notes to {out}")


def cmd_provider(args):
    rt = _rt(args)
    if args.action == "resume":
        rt.governor.resume_provider(args.name)
    _print([dict(r) for r in rt.db.all("SELECT * FROM provider_state")])


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="petai")
    p.add_argument("--home", help="workspace directory (default $PETAI_HOME or ./engagement)")
    p.add_argument("-e", "--engagement")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init").set_defaults(fn=cmd_init)

    e = sub.add_parser("engagement")
    e.add_argument("action", choices=["create", "list", "scope"])
    e.add_argument("--name", default="engagement")
    e.add_argument("--scope", help="JSON scope file")
    e.set_defaults(fn=cmd_engagement)

    t = sub.add_parser("target")
    t.add_argument("action", choices=["add", "list"])
    t.add_argument("address", nargs="?")
    t.add_argument("--name")
    t.add_argument("--weight", type=int, default=1)
    t.set_defaults(fn=cmd_target)

    k = sub.add_parser("task")
    k.add_argument("action", choices=["add", "list", "show", "cancel"])
    k.add_argument("id", nargs="?")
    k.add_argument("--type", default="agent.investigate")
    k.add_argument("--objective")
    k.add_argument("--target")
    k.add_argument("--priority", type=int, default=50)
    k.add_argument("--depends", nargs="*")
    k.add_argument("--max-invocations", type=int, default=5)
    k.add_argument("--max-executions", type=int, default=10)
    k.add_argument("--deadline", type=float, help="seconds")
    k.add_argument("--params", help="JSON")
    k.add_argument("--key", help="idempotency key")
    k.set_defaults(fn=cmd_task)

    r = sub.add_parser("run")
    r.add_argument("--watch", action="store_true", help="keep running when idle")
    r.add_argument("--max-seconds", type=float)
    r.add_argument("--fake", action="store_true", help="use the scripted fake provider (dry run)")
    r.set_defaults(fn=cmd_run)

    a = sub.add_parser("approvals")
    a.add_argument("action", choices=["list", "approve", "deny"])
    a.add_argument("id", nargs="?")
    a.add_argument("--actor")
    a.set_defaults(fn=cmd_approvals)

    o = sub.add_parser("obs")
    o.add_argument("action", choices=["list", "show", "review", "validate", "reject"])
    o.add_argument("id", nargs="?")
    o.add_argument("--kind")
    o.add_argument("--status")
    o.add_argument("--reason")
    o.set_defaults(fn=cmd_obs)

    x = sub.add_parser("explain")
    x.add_argument("id")
    x.set_defaults(fn=cmd_explain)

    li = sub.add_parser("lineage")
    li.add_argument("id")
    li.set_defaults(fn=cmd_lineage)

    sub.add_parser("metrics").set_defaults(fn=cmd_metrics)

    ex = sub.add_parser("export")
    ex.add_argument("--out")
    ex.set_defaults(fn=cmd_export)

    pv = sub.add_parser("provider")
    pv.add_argument("action", choices=["status", "resume"])
    pv.add_argument("name", nargs="?")
    pv.set_defaults(fn=cmd_provider)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
