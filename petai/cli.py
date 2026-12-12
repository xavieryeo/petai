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
from .secrets import SecretStore, SecretsError
from .engagements import (
    EngagementExists,
    EngagementService,
    ScopeFileError,
    load_scope_file,
    write_scope_template,
)
from .knowledge import KnowledgeBase
from .models import Budget, TaskSpec
from .observe import explain, export_obsidian, metrics
from .provider_state import ProviderStateStore
from .run_lock import SchedulerLocked, WorkspaceMoved
from .tasks import TaskRegistry
from .workspace import (
    NestedWorkspace,
    NotAWorkspace,
    destroy_workspace,
    find_workspace,
    initialize_workspace,
    is_workspace,
    open_workspace,
    plan_destroy,
)


def _home(args) -> Path:
    """The workspace: --home, else $PETAI_HOME, else this folder or its nearest parent that is one."""
    if explicit := args.home or os.environ.get("PETAI_HOME"):
        return Path(explicit).resolve()
    if found := find_workspace(Path.cwd()):
        return found
    message = (
        f"no PETAI workspace in {Path.cwd()} or any folder above it; "
        "create one with `petai init DIR --file FILE`, or pass --home DIR"
    )
    raise FileNotFoundError(message)


def _engagement(db: Database) -> str:
    """The workspace's engagement: a workspace holds exactly one, with its scope."""
    eid = EngagementService(db).current_id()
    if eid is None:
        sys.exit("this workspace has no scope yet; add it with `petai init --file FILE`")
    return eid


def _print_json(obj) -> None:
    """Records, for people and for `jq`."""
    print(json.dumps(obj, indent=2, default=str))


def _print_id(new_id: str) -> None:
    """The bare ID of something just created, so scripts can capture it."""
    print(new_id)


class UsageError(Exception):
    """Arguments argparse cannot validate on its own; reported with the usage line."""


TEMPLATE_HINT = "For a commented scope file to edit, run `petai template --file FILE`."


def cmd_template(args):
    """Write a scope file to edit; needs no workspace and opens no database."""
    write_scope_template(args.file)
    print(f"wrote {args.file}; edit it, then run `petai init DIR --file {args.file}`")


def cmd_init(args):
    """Create a workspace with its scope, or upgrade an existing workspace."""
    home = Path(args.dir or args.home or os.environ.get("PETAI_HOME") or ".").resolve()
    scope_file = None
    if args.file:
        try:
            scope_file = load_scope_file(args.file)  # before creating anything, so a bad file leaves no trace
        except ScopeFileError as exc:
            message = f"{exc}\n{TEMPLATE_HINT}"
            raise ScopeFileError(message) from exc
    elif not is_workspace(home):
        message = f"a new workspace needs its scope: petai init {args.dir or 'DIR'} --file FILE\n{TEMPLATE_HINT}"
        raise UsageError(message)
    initialize_workspace(home)
    if scope_file is None:
        print(f"workspace {home} is up to date")
        return
    with open_workspace(home) as ws:
        # The folder's name is the engagement's name.
        EngagementService(ws.db).create_engagement(home.name, scope_file.scope)
    print(f"initialised workspace {home}")


# Commands open the database read-only unless the action writes, so a new
# action that writes fails loudly instead of quietly gaining write access.
def cmd_scope(args):
    match args.action:
        case "show":
            with open_workspace(_home(args), read_only=True) as ws:
                _print_json(EngagementService(ws.db).scope(_engagement(ws.db)).model_dump())
        case "update":
            _update_scope(args)
        case _:
            raise NotImplementedError(args.action)


def _update_scope(args):
    """Make the scope match its edited file; print the old and new scope."""
    if not args.file:
        message = "scope update requires --file FILE (the scope file)"
        raise UsageError(message)
    scope_file = load_scope_file(args.file)  # before opening the database, so a bad file writes nothing
    with open_workspace(_home(args)) as ws:
        engagements = EngagementService(ws.db)
        eid = _engagement(ws.db)
        old = engagements.update(eid, scope_file.scope)
        _print_json({"old": old.model_dump(), "new": engagements.scope(eid).model_dump()})


def cmd_destroy(args):
    """Delete a finished engagement's workspace; without --yes, only show what would go."""
    if not args.yes:
        plan = plan_destroy(args.dir)
        _print_json({"workspace": str(plan.home), "delete": plan.owned, "keep": plan.kept})
        print(f"nothing deleted; add --yes to destroy {plan.home}", file=sys.stderr)
        sys.exit(1)
    done = destroy_workspace(args.dir)
    if done.kept:
        print(f"destroyed workspace {done.home}; kept files PETAI did not create: {', '.join(done.kept)}")
    else:
        print(f"destroyed workspace {done.home}")


def cmd_target(args):
    with open_workspace(_home(args), read_only=args.action != "add") as ws:
        engagements = EngagementService(ws.db)
        eid = _engagement(ws.db)
        if args.action == "add":
            artifacts = ArtifactStore(ws.db, ws.home / "artifacts")
            _print_id(engagements.add_target(eid, args.address, args.name, args.weight, artifacts=artifacts))
        else:
            _print_json(engagements.targets(eid))


def cmd_task(args):
    with open_workspace(_home(args), read_only=args.action not in {"add", "cancel"}) as ws:
        tasks = TaskRegistry(ws.db)
        eid = _engagement(ws.db)
        if args.action == "add":
            params = json.loads(args.params) if args.params else {}
            if args.skills:
                params["skills"] = [name.strip() for name in args.skills.split(",") if name.strip()]
            if args.provider:
                params["provider"] = args.provider
            if args.model:
                params["model"] = args.model
            spec = TaskSpec(
                type=args.type,
                objective=args.objective or args.type,
                target_id=args.target,
                priority=args.priority,
                dependencies=args.depends or [],
                budget=Budget(
                    max_invocations=args.max_invocations, max_executions=args.max_executions, deadline_s=args.deadline
                ),
                params=params,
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
        secrets_path = args.secrets or os.environ.get("PETAI_SECRETS")
        scheduler = build_scheduler(workspace, fake=args.fake, secrets_path=secrets_path)
        return await scheduler.run(
            until_idle=not args.watch, max_seconds=args.max_seconds, force_recover=args.force_recover
        )


def cmd_run(args):
    _print_json(asyncio.run(run_workspace(args)))


def cmd_secret(args):
    path = args.file or os.environ.get("PETAI_SECRETS")
    if not path:
        sys.exit("provide the secrets file with --file or $PETAI_SECRETS")
    try:
        _print_json(SecretStore(path).listing())
    except SecretsError as exc:
        sys.exit(f"secrets file: {exc}")


def cmd_obs(args):
    with open_workspace(_home(args), read_only=args.action not in {"review", "validate", "reject"}) as ws:
        artifacts = ArtifactStore(ws.db, ws.home / "artifacts")
        knowledge = KnowledgeBase(ws.db, artifacts)
        eid = _engagement(ws.db)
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
            _engagement(ws.db),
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
    p.add_argument(
        "--home",
        help="workspace directory (default: $PETAI_HOME, else this folder or its nearest parent that is a workspace)",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    tp = sub.add_parser("template", help="write a scope file to edit")
    tp.add_argument("--file", required=True)
    tp.set_defaults(fn=cmd_template)

    i = sub.add_parser("init", help="create a workspace with its scope, or upgrade one")
    i.add_argument("dir", nargs="?", help="workspace directory (default: --home, $PETAI_HOME or this folder)")
    i.add_argument("--file", help="scope file; required for a new workspace")
    i.set_defaults(fn=cmd_init)

    sc = sub.add_parser("scope", help="the workspace's scope")
    sc.add_argument("action", choices=["show", "update"])
    sc.add_argument("--file", help="update: the edited scope file")
    sc.set_defaults(fn=cmd_scope)

    d = sub.add_parser("destroy", help="delete a finished engagement's workspace")
    d.add_argument("dir")
    d.add_argument("--yes", action="store_true", help="do it; without --yes, only show what would be deleted")
    d.set_defaults(fn=cmd_destroy)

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
    k.add_argument("--skills", help="comma-separated skill names; osai-core is added automatically when available")
    k.add_argument("--provider", help="reasoning provider for this task")
    k.add_argument("--model", help="model override for this task")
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
    r.add_argument(
        "--secrets",
        help="secrets file; values are resolved into commands at run time. Defaults to $PETAI_SECRETS.",
    )
    r.set_defaults(fn=cmd_run)

    se = sub.add_parser("secret", help="the engagement's secrets file (names and bindings only; never values)")
    se.add_argument("action", choices=["list"])
    se.add_argument("--file", help="secrets file; or $PETAI_SECRETS")
    se.set_defaults(fn=cmd_secret)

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
        ScopeFileError,
        EngagementExists,
        NotAWorkspace,
        NestedWorkspace,
    ) as exc:
        p.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
