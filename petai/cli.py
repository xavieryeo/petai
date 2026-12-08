"""petai command line."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

from pydantic import ValidationError

from .approvals import ApprovalService
from .artifacts import ArtifactStore
from .bootstrap import build_scheduler
from .db import Database, SchemaError
from .engagements import EngagementService
from .knowledge import KnowledgeBase
from .models import Budget, TaskSpec
from .observe import explain, export_obsidian, metrics
from .policy import Scope
from .provider_state import ProviderStateStore
from .run_lock import SchedulerLocked, WorkspaceMoved
from .tasks import TaskRegistry
from .workspace import initialize_workspace, open_workspace


def _home(args) -> Path:
    return Path(args.home or os.environ.get("PETAI_HOME", "./engagement")).resolve()


def _engagement(db: Database, args) -> str:
    """The engagement named by -e, which must exist, or else the most recent one."""
    if eid := getattr(args, "engagement", None):
        if not db.one("SELECT 1 FROM engagements WHERE id=?", (eid,)):
            sys.exit(f"no engagement {eid}; see `petai engagement list`")
        return eid
    rows = db.all("SELECT id FROM engagements ORDER BY created_at DESC LIMIT 1")
    if not rows:
        sys.exit("no engagement; run `petai engagement create`")
    return rows[0]["id"]


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def cmd_init(args):
    home = _home(args)
    initialize_workspace(home)
    print(f"initialised workspace {home}")


class UsageError(Exception):
    """Arguments argparse cannot validate on its own; reported with the usage line."""


class ScopeFileError(Exception):
    """A --scope file that cannot be read or is not a valid scope."""


def _load_scope(path: str) -> Scope:
    try:
        return Scope.model_validate(json.loads(Path(path).read_text()))
    except OSError as exc:
        message = f"cannot read scope file {path}: {exc.strerror or exc}"
        raise ScopeFileError(message) from exc
    except json.JSONDecodeError as exc:
        message = f"scope file {path} is not valid JSON: {exc}"
        raise ScopeFileError(message) from exc
    except ValidationError as exc:
        message = f"scope file {path} is not a valid scope:\n{exc}"
        raise ScopeFileError(message) from exc


# Commands open the database read-only unless the action writes, so a new
# action that writes fails loudly instead of quietly gaining write access.
def cmd_engagement(args):
    match args.action:
        case "create":
            _create_engagement(args)
        case "show":
            _show_engagement(args)
        case "update":
            _update_engagement(args)
        case "list":
            _list_engagements(args)
        case _:
            raise NotImplementedError(args.action)


def _create_engagement(args):
    if not args.scope:
        message = "engagement create requires --scope FILE"
        raise UsageError(message)
    scope = _load_scope(args.scope)  # before opening the database, so a bad file writes nothing
    with open_workspace(_home(args)) as ws:
        print(EngagementService(ws.db).create_engagement(args.name, scope))


def _show_engagement(args):
    with open_workspace(_home(args), read_only=True) as ws:
        _print(EngagementService(ws.db).get(_engagement(ws.db, args)))


def _update_engagement(args):
    """Replace an engagement's scope; print the old and new scope."""
    if not args.scope:
        message = "engagement update requires --scope FILE"
        raise UsageError(message)
    new_scope = _load_scope(args.scope)  # before opening the database, so a bad file writes nothing
    with open_workspace(_home(args)) as ws:
        engagements = EngagementService(ws.db)
        eid = _engagement(ws.db, args)
        old_scope = engagements.update_scope(eid, new_scope)
        _print({"old": old_scope.model_dump(), "new": engagements.scope(eid).model_dump()})


def _list_engagements(args):
    with open_workspace(_home(args), read_only=True) as ws:
        _print([dict(r) for r in ws.db.all("SELECT id, name, created_at FROM engagements")])


def cmd_target(args):
    with open_workspace(_home(args), read_only=args.action != "add") as ws:
        engagements = EngagementService(ws.db)
        eid = _engagement(ws.db, args)
        if args.action == "add":
            print(
                engagements.add_target(
                    eid, args.address, args.name, args.weight, artifacts=ArtifactStore(ws.db, ws.home / "artifacts")
                )
            )
        else:
            _print([dict(r) for r in ws.db.all("SELECT * FROM targets WHERE engagement_id=?", (eid,))])


def cmd_task(args):
    with open_workspace(_home(args), read_only=args.action not in {"add", "cancel"}) as ws:
        tasks = TaskRegistry(ws.db)
        eid = _engagement(ws.db, args)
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
            print(tasks.create(eid, spec))
        elif args.action == "cancel":
            _print(tasks.request_cancel(args.id))
        elif args.action == "show":
            _print(tasks.get(args.id))
        else:
            for t in tasks.list(engagement_id=eid):
                indent = "  " * t["depth"]
                print(
                    f"{indent}{t['id']}  {t['state']:<11} p{t['priority']:<3} {t['type']:<18} "
                    f"{t['target_id'] or '-':<9} {t['objective'][:70]}"
                )


async def run_workspace(args):
    with open_workspace(_home(args)) as workspace:
        scheduler = build_scheduler(workspace, fake=args.fake)
        return await scheduler.run(
            until_idle=not args.watch, max_seconds=args.max_seconds, force_recover=args.force_recover
        )


def cmd_run(args):
    _print(asyncio.run(run_workspace(args)))


def cmd_approvals(args):
    with open_workspace(_home(args), read_only=args.action not in {"approve", "deny"}) as ws:
        approvals = ApprovalService(ws.db)
        if args.action == "list":
            _print(
                [
                    dict(r) | {"action": json.loads(r["action"])}
                    for r in ws.db.all("SELECT * FROM approvals WHERE status='pending' ORDER BY created_at")
                ]
            )
        else:
            approvals.decide_approval(
                args.id, args.action == "approve", actor=args.actor or os.environ.get("USER", "human")
            )
            print(f"{args.id} {args.action}d")


def cmd_obs(args):
    with open_workspace(_home(args), read_only=args.action not in {"review", "validate", "reject"}) as ws:
        artifacts = ArtifactStore(ws.db, ws.home / "artifacts")
        knowledge = KnowledgeBase(ws.db, artifacts)
        eid = _engagement(ws.db, args)
        if args.action == "list":
            for o in knowledge.query(
                eid,
                kind=args.kind,
                statuses=tuple(args.status.split(",")) if args.status else ("candidate", "observed", "validated"),
            ):
                print(f"{o['id']}  {o['status']:<10} {o['kind']:<8} {o['target_id'] or '-':<9} {o['statement'][:100]}")
        elif args.action == "show":
            o = knowledge.get(args.id)
            o["evidence"] = [
                e | {"excerpt": artifacts.excerpt(e["artifact_id"], e["selector"])}
                for e in knowledge.evidence_for(args.id)
            ]
            o["integrity_problems"] = knowledge.verify(args.id)
            _print(o)
        elif args.action == "review":
            o = knowledge.get(args.id)
            spec = TaskSpec(
                type="review.finding",
                objective=f"Evidence review of {args.id}",
                target_id=o["target_id"],
                priority=60,
                params={"observation_id": args.id},
                idempotency_key=f"review:{args.id}",
            )
            print(TaskRegistry(ws.db).create(eid, spec))
        elif args.action in ("validate", "reject"):
            knowledge.set_status(
                args.id,
                "validated" if args.action == "validate" else "rejected",
                actor=f"human:{os.environ.get('USER', 'human')}",
                reason=args.reason or "",
            )


def cmd_explain(args):
    with open_workspace(_home(args), read_only=True) as ws:
        for e in explain(ws.db, args.id):
            ts = time.strftime("%H:%M:%S", time.localtime(e.pop("ts")))
            e.pop("seq")
            kind = e.pop("kind")
            print(f"{ts}  {kind:<22} {json.dumps(e, default=str)}")


def cmd_lineage(args):
    with open_workspace(_home(args), read_only=True) as ws:
        artifacts = ArtifactStore(ws.db, ws.home / "artifacts")
        for n in artifacts.lineage(args.id):
            row = ws.db.one("SELECT type, metadata FROM nodes WHERE id=?", (n["id"],))
            print(f"{'  ' * n['depth']}{n['id']}  {row['type'] if row else '?'}")


def cmd_metrics(args):
    with open_workspace(_home(args), read_only=True) as ws:
        _print(metrics(ws.db))


def cmd_export(args):
    with open_workspace(_home(args), read_only=True) as ws:
        artifacts = ArtifactStore(ws.db, ws.home / "artifacts")
        out = Path(args.out or ws.home / "exports" / "obsidian")
        count = export_obsidian(
            _engagement(ws.db, args),
            out,
            db=ws.db,
            tasks=TaskRegistry(ws.db),
            knowledge=KnowledgeBase(ws.db, artifacts),
            artifacts=artifacts,
        )
        print(f"wrote {count} notes to {out}")


def cmd_provider(args):
    with open_workspace(_home(args), read_only=args.action != "resume") as ws:
        state = ProviderStateStore(ws.db)
        if args.action == "resume":
            state.resume_provider(args.name)
        _print(state.status())


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="petai")
    p.add_argument("--home", help="workspace directory (default $PETAI_HOME or ./engagement)")
    p.add_argument("-e", "--engagement")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init").set_defaults(fn=cmd_init)

    e = sub.add_parser("engagement")
    e.add_argument("action", choices=["create", "list", "show", "update"])
    e.add_argument("--name", default="engagement")
    e.add_argument("--scope", help="JSON scope file (create, update)")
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
    r.add_argument(
        "--force-recover",
        action="store_true",
        help="reclaim running tasks whose leases have not expired; only after confirming the old scheduler stopped",
    )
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
    return p


def main(argv: list[str] | None = None) -> None:
    p = build_parser()
    args = p.parse_args(argv)
    try:
        args.fn(args)
    except UsageError as exc:
        p.error(str(exc))
    except (FileNotFoundError, SchemaError, SchedulerLocked, WorkspaceMoved, ScopeFileError) as exc:
        p.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
