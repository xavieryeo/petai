# PETAI

Resource-constrained, event-driven task orchestration for **authorised** security assessments.

> The scheduler is deterministic, the workers are intelligent, and the resource governor is independent of both.

## Architecture

| Engine | Module | Responsibility |
| --- | --- | --- |
| Workspace | `petai/workspace.py` | Paths, loaded configuration and one scoped database connection; explicit initialization and migration |
| Database | `petai/db.py`, `petai/orm.py`, `petai/migrations/` | SQLAlchemy models and transactions over one SQLite connection; Alembic migrations |
| Composition | `petai/bootstrap.py`, `petai/cli.py` | Construct only the services needed by a command; build a fresh scheduler for each run |
| Engagements | `petai/engagements.py` | Scope and targets |
| Task registry | `petai/tasks.py` | Persistent DAG, materialised ancestry paths, state machine, idempotency keys |
| Scheduler | `petai/scheduler.py` | DAG readiness → smooth weighted round robin across targets → priority + aging → admission. Run lock, leases, cancellation, deadlines, journalled decisions |
| Job coordinator | `petai/jobs.py` | Dispatch to runners and apply outcomes through the task state machine, including retries and budgets |
| Reasoning runner | `petai/reasoning.py` | Use the admitted route, assemble prompts, invoke providers and record context, responses and provenance |
| Recovery | `petai/recovery.py` | Reconcile abandoned tasks under the scheduler lock |
| Resource governor | `petai/governor.py` | Run-local global / per-provider / per-target slots and individually tracked grants |
| Provider state | `petai/provider_state.py` | Durable pause/resume state, quota vs throttle handling; independent of scheduler counters |
| Model router | `petai/router.py` | One shared model and reasoning effort for every LLM workload |
| Policy engine | `petai/policy.py` | Scope (IP/CIDR/hostname globs) |
| Executor | `petai/executor.py`, `petai/authorization.py` | Revalidate authorized requests at execution, own child processes, deadlines, process-group kill, output → immutable artifacts |
| Artifact engine | `petai/artifacts.py` | Content-addressed blobs (sha256), typed nodes and edges, recursive lineage |
| Knowledge engine | `petai/knowledge.py` | Versioned observations, evidence by line/byte range with excerpt hashes, verification |
| Context engine | `petai/context.py` | Per-invocation bundle (ancestry, live observations, full numbered output and evidence), persisted as an artifact |
| Providers | `petai/providers/` | Claude through the Claude Agent SDK (native Claude Code login, built-in tools disabled), OpenAI-compatible chat completions, fake for tests |

**Handlers** (`petai/handlers/`) are cheap step functions. They receive task-local data and capabilities for reading artifacts, recording observations, submitting children, and writing reports. They return the next job they need (`ReasonJob`, `ExecJob`, `Wait`, `Done`, `Fail`), and the scheduler admits it against the governor. No slot is held while a task waits: this is cooperative multitasking at task level. Models propose actions as structured output; the executor rechecks the current scope, task status and budget before starting a process. Any installed program may run; the scope limits only the hosts a command names (its target and any host in its arguments).

`Workspace` has only `home`, `config`, and `db`. The former `Runtime` API and `StepContext.rt` have been removed. Components receive explicit dependencies; no component looks up services through the workspace. These Python boundaries prevent accidental access, but do not sandbox hostile handlers or subprocesses.

Storage: `petai.db` (SQLite WAL, authoritative), `artifacts/sha256/..` (immutable blobs), `exports/` (generated Markdown).

Application code reaches the database through SQLAlchemy models (`petai/orm.py`). Every access runs in an explicit transaction: `with db:` for writes (`BEGIN IMMEDIATE`, nestable) and `with db.read():` for reads. The session never starts one by itself, so a query outside both fails instead of holding a lock or losing a write. Each transaction ends with the session cleared, so a long-running scheduler always reads current rows, including changes made by the CLI. Services return plain dicts with JSON columns decoded; those are copies, so callers can change them and pass them back. The raw `db.execute`, `db.one` and `db.all` helpers remain for tests and diagnostics, and a test keeps them out of application code.

Alembic owns the schema (`petai/migrations/versions/`). `petai init` applies migrations in-process under the workspace lock; there is no `alembic.ini`. Revision `0001` is the initial schema. Revision `0002` makes a workspace hold one engagement: it drops engagement archiving, and refuses, unchanged, a workspace with more than one engagement; purge the ones you no longer need with the previous release (`petai -e ENG engagement delete --purge --yes`) first. To change the schema, write a revision in `petai/migrations/versions/` with `down_revision` set to the current head and update the models; `tests/test_orm.py` fails if the models and the migrated schema differ. A workspace at an older revision must be migrated with `petai init` before other commands open it, and one at a revision this release does not know is refused unchanged.

### Workspace and run lifecycle

`petai init` creates a workspace or explicitly migrates an existing one. Stop the scheduler before upgrading: initialization and scheduling share an exclusive lock. All other commands open existing state and validate the schema. Inspection commands use SQLite read-only connections and do not initialize schema or artifact directories. Export writes generated notes, while reading workspace state through a read-only connection.

Workspace initialization and scheduling hold an exclusive `flock` on a descriptor for the workspace directory itself; there is no lock file. The lock follows the directory's inode, so symlink aliases, bind mounts and a renamed workspace all conflict, across network, PID and mount namespaces that share the filesystem. The kernel releases it when the descriptor closes, including on a crash, and executed tools never inherit it. A directory created at the path of a moved workspace is a different workspace and can be locked; a running scheduler checks every tick that its path still resolves to the locked directory, and stops and cancels its work if the workspace was moved, replaced or deleted. Do not move a workspace while a scheduler runs.

The lock is cooperative, not an authorization boundary. A local process that can open the workspace directory can also take the lock and prevent scheduling; restrict the workspace with directory permissions. Atomic READY-task claims reject stale, cancelled or expired selections but do not enable multiple schedulers: recovery and resource admission still depend on exclusive workspace ownership.

A run acquires the lock, recovers abandoned tasks, activates provider adapters, and starts admission. Recovery refuses to start if any running task holds an unexpired lease from another scheduler, because that scheduler may still be running beyond the lock's reach; after a crash, wait for the leases to expire (`scheduler.lease_s`, 60 s by default) or run `petai run --force-recover` once you have confirmed the old scheduler stopped. A forced recovery is journalled. A clean exit expires the run's own leases, so an immediate restart is never blocked. On exit it drains or cancels jobs, releases grants, closes owned process and adapter resources, then releases the lock. The caller closes the workspace connection. A `Scheduler` is single-use; each call to `build_scheduler` creates fresh admission counters. Provider pauses persist across runs. Operator shutdown still cancels running tasks; task deadlines still fail them.

For Python callers:

```python
from pathlib import Path

from petai.bootstrap import build_scheduler
from petai.tasks import TaskRegistry
from petai.workspace import initialize_workspace, open_workspace

home = Path("lab")
initialize_workspace(home)  # explicit setup/upgrade, not part of normal opens
# `petai init lab --file scope.toml` also stores the scope, named after the folder:
# EngagementService(ws.db).create_engagement(home.name, scope)

with open_workspace(home, read_only=True) as ws:
    tasks = TaskRegistry(ws.db).list()


async def run():
    with open_workspace(home) as ws:
        scheduler = build_scheduler(ws, fake=True)
        return await scheduler.run()
```

`build_scheduler(ws, factories={...})` activates adapters after recovery and closes adapters that expose `aclose()`, including when activation or execution fails. `providers={...}` accepts borrowed adapter instances for callers that manage their lifecycle. Fake configuration is resolved on a copy before composition; workspace configuration remains unchanged.

## Quick start

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then run these commands from the project directory. PETAI requires Python 3.14 or newer; `.python-version` selects Python 3.14 for project commands. `uv` manages Python and `.venv` automatically; no activation is needed.

```bash
uv sync --locked
uv run petai template --file scope.toml      # writes a commented scope file; edit it first
uv run petai init lab --file scope.toml      # a workspace for this engagement, named "lab", with petai.toml defaults
cd lab                                       # commands find the workspace from here, or any folder inside it
uv run petai target add 192.168.2.20
uv run petai task add --type recon.port_scan --target TGT-0001 --objective "Enumerate services"
uv run petai task add --type report.draft --depends TASK-0001 --objective "Report"
uv run petai run                 # Claude; `uv run petai run --fake` for a dry run
uv run petai task list
uv run petai obs list
uv run petai obs show OBS-0001
uv run petai obs review OBS-0003  # Claude reviews the evidence behind the finding
uv run petai explain TASK-0002    # why it ran when it did, which model, every transition
uv run petai lineage OBS-0003     # provenance back to raw output, execution and task
uv run petai metrics             # queue waits, fairness, tokens, retries, denials
uv run petai export              # Obsidian-compatible notes
cd .. && uv run petai destroy lab --yes   # when the engagement is finished
```

A workspace is one engagement: its scope, targets, tasks, journal and artifacts in one folder. Commands find the workspace the way git finds a repository, in the current folder or the nearest folder above it; `--home DIR` or `$PETAI_HOME` choose one explicitly. Workspaces cannot be nested.

Files you edit are TOML: `petai.toml` configures the workspace, and a scope file holds its rules of engagement in a `[scope]` table. The workspace folder's name is the engagement's name. `petai template --file FILE` writes a commented scope file ([`petai/templates/scope.toml`](petai/templates/scope.toml)) and never overwrites a file. `petai init DIR --file FILE` creates the workspace with its scope, and `petai scope update --file FILE` makes the scope match its edited file and journals what changed; `petai scope show` prints the stored scope. Both refuse the template until it is edited, comparing the parsed scope, so comments, spacing and key order do not matter, and every `init` error points to `petai template`. The workspace database stays the source of truth; the scope file stays yours and is never copied into the workspace. Files from before scope files had a `name`; delete that line. Unknown keys in a scope are errors, so a misspelt `exclude` cannot silently leave a host in scope.

## Secrets

Credentials live in a TOML file that stays yours, like the scope file: PETAI never copies a secret's value into the database, the journal, artifacts or the model's context. A reasoning agent sees a secret's name, its host binding and a hint, and refers to it by placeholder; the real value is spliced into the command's argv only as the process is spawned, and redacted back out of the command's output.

```toml
# secrets.toml — pass it with `petai run --secrets secrets.toml`, or set $PETAI_SECRETS.
smb_guest = "guest"                     # bare form: usable on any in-scope host

[elk_pass]                              # table form: confined to its hosts
value = "paste-the-discovered-password-here"
hosts = ["192.168.193.155"]             # a host-bound secret can go nowhere else
hint  = "elastic superuser for the SIEM"
```

An agent uses one by putting `${secret:NAME}` in a command argument, e.g. `curl -u elastic:${secret:elk_pass} https://192.168.193.155:9200/...`. The stored command keeps the `${secret:...}` placeholder; only the child process receives the value. A reference to a host-bound secret in a command that names any host outside its binding is denied and journalled the same way an out-of-scope host is, so the SIEM credential can never be sent to the box you are attacking. An unknown secret name is denied too — and because the file is re-read on every attempt, a credential discovered mid-engagement is usable as soon as you add it to the file; the task retries and picks it up. `petai secret list --file secrets.toml` prints the names, bindings and hints, never the values. Unknown keys and a missing `value` are errors, so a misspelt `host` cannot silently widen where a credential may be sent.

When an engagement is finished, `petai destroy DIR` shows what it would delete and `--yes` deletes it. It removes only what PETAI created (`petai.db`, `petai.toml`, `artifacts/`, `exports/`), keeps any other files and the folder that holds them, refuses a folder that is not a workspace, a symbolic link, or the folder you are in, and refuses while a scheduler holds the workspace lock: stop `petai run` first.

Built-in task types: `recon.port_scan` (nmap; XML parsed in Python), `agent.investigate` (a loop of model reasoning, a policy-checked command and evidence-cited observations), `review.finding`, `report.draft`, and `report.osai` (deterministic, incremental OSAI report generation).

## Models and workloads

| Workload | Model | Effort |
| --- | --- | --- |
| Investigations, scan follow-up triage, and investigation subtasks (`agent.investigate`) | `claude-opus-4-6` | `high`, adaptive thinking |
| Evidence-based finding reviews (`review.finding`) | `claude-opus-4-6` | `high`, adaptive thinking |
| Report drafting (`report.draft`, when findings exist and `use_model` is true) | `claude-opus-4-6` | `high`, adaptive thinking |

These are the only built-in tasks that call an LLM. Port scanning and XML parsing, scheduling, routing, resource limits, policy checks, evidence integrity checks, and exports are deterministic. A report with no findings, or with `use_model` set to false, is assembled in Python.

Every reasoning job uses the scalar `model` and `effort` settings under `[providers.claude]` in `petai.toml`. Claude uses the native Claude Code login. Reviews run in fresh sessions using the finding and its evidence.

A reasoning task waits when Claude is busy, paused, or unavailable. `run --fake` uses the scripted provider for all reasoning jobs during a dry run. Deterministic handlers run directly without model calls.

The configured provider is always enabled. PETAI imposes no per-invocation timeout on Claude calls; existing `enabled` and provider `timeout_s` settings are ignored and can be removed. Explicit task deadlines, cancellation, and command execution timeouts still apply.

PETAI bounds stdout/stderr excerpts with artifact references, but complete command output is still collected in memory before artifact storage. There is no whole-prompt token budget or target-observation count cap, and Claude SDK calls have no PETAI turn cap. The SDK and model's own limits still apply. Legacy `context_token_budget` and `max_output_bytes` settings are ignored and can be removed.

`slots` limits simultaneous calls. Ordinary provider failures use the task's retry budget. Rate-limit responses, exhausted quotas, and authentication errors pause the provider. Legacy `circuit_breaker_failures` and `circuit_breaker_cooldown_s` settings are ignored and can be removed.

Model and effort are included in the invocation context artifacts and the events shown by `petai explain`. Metrics group invocations by model. `petai init` writes these defaults for new workspaces and migrates existing databases, preserving tasks, invocation records, evidence, and the event journal. Normal opens reject incompatible schemas without migrating them. For an older configuration, remove `provider_order`, `[task_providers]`, and other provider sections, and replace the `models` map with `model = "claude-opus-4-6"` under `[providers.claude]`.

## OSAI skills and OpenAI-compatible providers

The repository's `skills/` directory contains OSAI methodology packs. Select them per task; `osai-core` is prepended automatically when available:

~~~
uv run petai task add --type agent.investigate --skills rag-pipelines,web --objective "Assess retrieval and tool trust boundaries"
~~~

Set `PETAI_SKILLS` to use a different skill directory. Each skill lives in `skills/<name>/skill.toml` and `skills/<name>/SKILL.md`. Selected skill names, versions, and content hashes are stored in the invocation context artifact. `--provider` and `--model` override the default provider and model for one task.

An OpenAI-compatible provider can use a hosted or local chat-completions endpoint:

~~~toml
provider = "openai"

[providers.openai]
model = "your-model-name"
base_url = "https://your-endpoint.example/v1"
api_key_env = "OPENAI_API_KEY"
# fallback = "claude"  # optional provider fallback
~~~

Set the API key in `OPENAI_API_KEY` (or another variable named by `api_key_env`). Local endpoints may omit the key. Use `fallback = "claude"` on an OpenAI provider entry, or `fallback = "openai"` on the Claude entry, to try the alternate provider when the primary one is unavailable.

## Multi-host state and OSAI reports

Investigation observations support structured `credential`, `access`, `route`, `chain`, `action`, and `proof` records. Their `data` objects can carry secret references, access levels, reproduction steps, screenshots, proof files, points, and limitations. Observed or validated access-related records are shared with other targets; ordinary target facts remain target-local.

Model context includes bounded, numbered stdout and stderr excerpts with artifact references for omitted content. Tune the limits in `petai.toml`:

~~~toml
[context]
max_artifact_chars = 8000
max_total_output_chars = 60000
max_shared_observations = 50
~~~

A successful identical command is not repeated automatically. The model receives the original execution ID as feedback and must set `revalidate=true` with a reason to run it again.

Create a deterministic OSAI report at any point:

~~~
uv run petai task add --type report.osai --objective "Generate the current OSAI report"
~~~

A validated `review.finding` also spawns `report.osai`, producing a fresh report artifact after validation. Each report contains scope, per-target access paths, commands and relevant output, scripts and modifications, screenshots, proof files and points, reproduction steps, limitations, and explicit missing evidence. Unvalidated findings are excluded. **Human review is required before submission.**

## Feasibility and remaining exam blockers

**Verdict: plausible, but currently unproven for the real OSAI exam.** The repository has useful orchestration, skill loading, multi-host context, and report generation. It does not yet have a demonstrated passing engagement. **Do not treat feature presence, passing unit tests, or a polished report as evidence of exam readiness.**

Current validation is **226 passing tests** and local mocked-provider tests. There has been no live external-model assessment or complete mixed AI/AD mock exam.

Strict blockers:

1. **No passing evidence.** There is no measured 75-point mock, no timing data, and no evidence that two independent attack chains can be completed.
2. **`--fake` is not a no-op simulation.** It replaces model calls, but deterministic tasks such as Nmap still execute against the target.
3. **Validation can be circular.** A model can create access/credential observations, those records are automatically marked `observed` and shared, and another model can mark a finding `validated` from excerpts. This is not independent exploit reproduction and can propagate hallucinated access across hosts.
4. **The skills are methodology, not implementations of exploit paths.** AI, RAG, MCP, AD, and multi-agent success still depends on model knowledge and behavior. There are no deterministic OSAI technique handlers or passing evaluations for the generated skills.
5. **Provider compatibility is unproven.** Only a local mock server has been exercised. Endpoint-specific JSON-schema support, refusal behavior, content formats, and model quality may differ. A malformed answer or content-level refusal does not trigger the fallback provider.
6. **Evidence and scoring remain manual.** There is no automatic proof-file verification, screenshot capture, score total, portal flag submission, or guarantee that a model records the required fields.
7. **The generated report is not a submission package.** `report.osai` creates Markdown, not the required PDF and password-free `.7z`. Reproduction steps, screenshots, and final packaging still require human work.
8. **Defaults can stop an engagement early.** Recon defaults to the top 100 ports, task invocation/execution budgets are small, and there is no engagement-wide 24-hour deadline or cost ceiling.
9. **Segmented-network support is not automatic.** New target onboarding, pivots, and proxy management remain operator responsibilities. Child tasks inherit their parent's target.
10. **Duplicate detection is syntactic.** Only an identical successful argv is blocked; equivalent commands can still repeat work.

### Minimum acceptance test before scheduling the exam

- Complete two independent authorized mock engagements, each exceeding 75 points.
- Complete at least one mixed AI/traditional chain and one Windows/AD chain without operator rescue.
- Produce a report whose commands, outputs, scripts, screenshots, proofs, and numbered steps are independently reproducible.
- Repeat the runs with the exact provider/model configuration intended for the exam.

If those tests fail, the remaining work is exam-performance tuning, not more platform features.

## Development

`uv sync` installs the project in editable mode with the Claude Agent SDK. It also includes the `dev` dependency group (`httpx2`, `pytest`, and `ruff`) by default.

```bash
uv sync --locked
uv run --locked pytest
```

Keep `uv.lock` in version control for reproducible installs. After changing dependencies in `pyproject.toml`, run `uv lock` and `uv sync` to update the lockfile and environment.

Pytest uses strict marker validation. Ruff targets Python 3.14 with a 120-character formatting width. The `E501` rule checks for overlong Python lines that the formatter cannot wrap automatically, subject to Ruff's standard exceptions for URLs, unbroken words, and pragma comments.

```bash
uv run --locked ruff format .          # format Python code at 120 columns
uv run --locked ruff check .           # enforce lint rules, including E501
uv run --locked ruff format --check .  # verify formatting without changing files
```

## Notes

- The concurrency limits in `petai.toml` are starting hypotheses. Subscription allowance is the real constraint: running more sessions concurrently gives no more capacity.
- When an allowance is exhausted, the provider is paused until it resets rather than retried. On an auth failure it stays paused until `petai provider resume <name>`.
- On restart, orphaned non-idempotent commands go to `dead_letter`. Execution records do not include a verifiable process identity, so recovery never signals their persisted PIDs. An orphan with a live PID also goes to `dead_letter` for operator reconciliation, even if the job is idempotent.
- Cancellation and command timeouts kill and reap owned process groups and preserve available output as execution evidence. Output remains collected in memory without a size cap.
- Not yet built: adaptive (AIMD) concurrency, usage-aware admission, OpenTelemetry export, Claude session resume across invocations.
