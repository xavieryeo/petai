"""petai command line."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

from .artifacts import ArtifactStore
from .bootstrap import build_scheduler
from .db import Database, SchemaError
from .engagements import (
    EngagementFile,
    EngagementFileError,
    EngagementService,
    EngagementStateError,
    load_engagement_file,
    write_engagement_template,
)
from .knowledge import KnowledgeBase
from .models import Budget, TaskSpec
from .observe import explain, export_obsidian, metrics
from .provider_state import ProviderStateStore
from .run_lock import SchedulerLocked, WorkspaceMoved, workspace_lock
from .tasks import TaskRegistry
from .workspace import initialize_workspace, open_workspace


def _home(args) -> Path:
    return Path(args.home or os.environ.get("PETAI_HOME", "./engagement")).resolve()


def _engagement(db: Database, args) -> str:
    """The engagement named by -e, which must exist, or else the most recent one."""
    engagements = EngagementService(db)
    if eid := getattr(args, "engagement", None):
        if not engagements.exists(eid):
            sys.exit(f"no engagement {eid}; see `petai engagement list`")
        return eid
    latest = engagements.latest_id()
    if latest is None:
        sys.exit("no engagement; run `petai engagement create`")
    return latest


def _print_json(obj) -> None:
    """Records, for people and for `jq`."""
    print(json.dumps(obj, indent=2, default=str))


def _print_id(new_id: str) -> None:
    """The bare ID of something just created, so scripts can capture it."""
    print(new_id)


def cmd_init(args):
    home = _home(args)
    initialize_workspace(home)
    print(f"initialised workspace {home}")


class UsageError(Exception):
    """Arguments argparse cannot validate on its own; reported with the usage line."""


# Commands open the database read-only unless the action writes, so a new
# action that writes fails loudly instead of quietly gaining write access.
def cmd_engagement(args):
    match args.action:
        case "template":
            _write_engagement_template(args)
        case "create":
            _create_engagement(args)
        case "show":
            _show_engagement(args)
        case "update":
            _update_engagement(args)
        case "list":
            _list_engagements(args)
        case "delete":
            _delete_engagement(args)
        case "restore":
            _restore_engagement(args)
        case _:
            raise NotImplementedError(args.action)


TEMPLATE_HINT = "For a commented template to edit, run `petai engagement template --file FILE`."


def _write_engagement_template(args):
    """Write a template to edit; needs no workspace and opens no database."""
    if not args.file:
        message = "engagement template requires --file FILE (where to write the template)"
        raise UsageError(message)
    write_engagement_template(args.file)
    print(f"wrote {args.file}; edit it, then run `petai engagement create --file {args.file}`")


def _create_engagement(args):
    try:
        engagement = _engagement_file(args)  # before opening the database, so a bad file writes nothing
    except (UsageError, EngagementFileError) as exc:
        # Every problem with the file gets the same way forward.
        message = f"{exc}\n{TEMPLATE_HINT}"
        raise type(exc)(message) from exc
    with open_workspace(_home(args)) as ws:
        _print_id(EngagementService(ws.db).create_engagement(engagement.name, engagement.scope))


def _show_engagement(args):
    with open_workspace(_home(args), read_only=True) as ws:
        _print_json(EngagementService(ws.db).get(_engagement(ws.db, args)))


def _update_engagement(args):
    """Make an engagement match its file; print the old and new name and scope."""
    engagement = _engagement_file(args)  # before opening the database, so a bad file writes nothing
    with open_workspace(_home(args)) as ws:
        engagements = EngagementService(ws.db)
        eid = _engagement(ws.db, args)
        old = engagements.update(eid, name=engagement.name, scope=engagement.scope)
        current = engagements.get(eid)
        _print_json({"old": old, "new": {"name": current["name"], "scope": current["scope"]}})


def _engagement_file(args) -> EngagementFile:
    if not args.file:
        message = f"engagement {args.action} requires --file FILE (a TOML engagement file)"
        raise UsageError(message)
    return load_engagement_file(args.file)


def _list_engagements(args):
    with open_workspace(_home(args), read_only=True) as ws:
        _print_json(EngagementService(ws.db).list(include_archived=args.archived))


def _named_engagement(args) -> str:
    """Deleting and restoring never fall back to the latest engagement: -e is required."""
    if not args.engagement:
        message = f"engagement {args.action} requires -e ENGAGEMENT; it never defaults to the latest engagement"
        raise UsageError(message)
    return args.engagement


def _delete_engagement(args):
    """Archive an engagement, or with --purge remove it and its data; only with --yes."""
    eid = _named_engagement(args)
    home = _home(args)
    with open_workspace(home) as ws, workspace_lock(home):  # no scheduler may run meanwhile
        engagements = EngagementService(ws.db)
        _engagement(ws.db, args)  # exits for an unknown engagement
        if not args.yes:
            action = "purge" if args.purge else "archive"
            _print_json({"engagement": engagements.get(eid), "action": action, "contents": engagements.contents(eid)})
            engagements.check_deletable(eid, purge=args.purge)
            print(f"nothing changed; add --yes to {action} {eid}", file=sys.stderr)
            sys.exit(1)
        if args.purge:
            removed = engagements.purge(eid, artifacts=ArtifactStore(ws.db, ws.home / "artifacts"))
            _print_json({"purged": eid, "removed": removed})
        else:
            _print_json(engagements.archive(eid))


def _restore_engagement(args):
    eid = _named_engagement(args)
    with open_workspace(_home(args)) as ws:
        _engagement(ws.db, args)
        _print_json(EngagementService(ws.db).restore(eid))


def cmd_target(args):
    with open_workspace(_home(args), read_only=args.action != "add") as ws:
        engagements = EngagementService(ws.db)
        eid = _engagement(ws.db, args)
        if args.action == "add":
            artifacts = ArtifactStore(ws.db, ws.home / "artifacts")
            _print_id(engagements.add_target(eid, args.address, args.name, args.weight, artifacts=artifacts))
        else:
            _print_json(engagements.targets(eid))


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
            _print_id(tasks.create(eid, spec))
        elif args.action == "cancel":
            _print_json(tasks.request_cancel(args.id))
        elif args.action == "show":
            _print_json(tasks.get(args.id))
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
    _print_json(asyncio.run(run_workspace(args)))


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
            _print_json(o)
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
            _print_id(TaskRegistry(ws.db).create(eid, spec))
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
            node = artifacts.node(n["id"])
            print(f"{'  ' * n['depth']}{n['id']}  {node['type'] if node else '?'}")


def cmd_metrics(args):
    with open_workspace(_home(args), read_only=True) as ws:
        _print_json(metrics(ws.db))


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
        _print_json(state.status())


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="petai")
    p.add_argument("--home", help="workspace directory (default $PETAI_HOME or ./engagement)")
    p.add_argument("-e", "--engagement")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init").set_defaults(fn=cmd_init)

    e = sub.add_parser("engagement")
    e.add_argument("action", choices=["template", "create", "list", "show", "update", "delete", "restore"])
    e.add_argument("--file", help="TOML engagement file: name and [scope] (template writes one to edit)")
    e.add_argument("--archived", action="store_true", help="list: include archived engagements")
    e.add_argument("--purge", action="store_true", help="delete: remove the engagement and its data, not archive it")
    e.add_argument("--yes", action="store_true", help="delete: do it; without --yes, only show what would change")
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
    except (
        FileNotFoundError,
        SchemaError,
        SchedulerLocked,
        WorkspaceMoved,
        EngagementFileError,
        EngagementStateError,
    ) as exc:
        p.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
