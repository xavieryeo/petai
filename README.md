# PETAI

Resource-constrained, event-driven task orchestration for **authorised** security assessments.

> The scheduler is deterministic, the workers are intelligent, and the resource governor is independent of both.

## Architecture

| Engine | Module | Responsibility |
| --- | --- | --- |
| Task registry | `petai/tasks.py` | Persistent DAG, materialised ancestry paths, state machine, idempotency keys |
| Scheduler | `petai/scheduler.py` | DAG readiness → smooth weighted round robin across targets → priority + aging → admission. Leases, recovery, cancellation, deadlines, journalled decisions |
| Resource governor | `petai/governor.py` | Global / per-provider / per-target reasoning slots, process slots, quota vs throttle handling |
| Model router | `petai/router.py` | One shared model and reasoning effort for every LLM workload |
| Policy engine | `petai/policy.py` | Scope (IP/CIDR/hostname globs), tool allowlist, denied args, time window, human approval gates |
| Executor | `petai/executor.py` | argv only (no shell), deadlines, process-group kill, output → immutable artifacts |
| Artifact engine | `petai/artifacts.py` | Content-addressed blobs (sha256), typed nodes and edges, recursive lineage |
| Knowledge engine | `petai/knowledge.py` | Versioned observations, evidence by line/byte range with excerpt hashes, verification |
| Context engine | `petai/context.py` | Per-invocation bundle (ancestry, live observations, full numbered output and evidence), persisted as an artifact |
| Providers | `petai/providers/` | Claude through the Claude Agent SDK (native Claude Code login, built-in tools disabled), fake for tests |

**Handlers** (`petai/handlers/`) are cheap step functions. They never call a model or run a process directly. They return the next job they need (`ReasonJob`, `ExecJob`, `Wait`, `Done`, `Fail`), and the scheduler admits it against the governor. No slot is held while a task waits: this is cooperative multitasking at task level. Models propose actions as structured output, and only the runtime executes them, after a policy check.

Storage: `state.db` (SQLite WAL, authoritative), `artifacts/sha256/..` (immutable blobs), `exports/` (generated Markdown).

## Quick start

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then run these commands from the project directory. PETAI requires Python 3.14 or newer; `.python-version` selects Python 3.14 for project commands. `uv` manages Python and `.venv` automatically; no activation is needed.

```bash
uv sync --locked
export PETAI_HOME=./engagement
uv run petai init                            # writes petai.toml with concurrency defaults
uv run petai engagement create --name lab --scope examples/scope.json
uv run petai target add 10.10.10.5
uv run petai task add --type recon.port_scan --target TGT-0001 --objective "Enumerate services"
uv run petai task add --type report.draft --depends TASK-0001 --objective "Report"
uv run petai run                 # Claude; `uv run petai run --fake` for a dry run
uv run petai approvals list      # approve / deny gated commands, then `uv run petai run` again
uv run petai task list
uv run petai obs list
uv run petai obs show OBS-0001
uv run petai obs review OBS-0003  # Claude reviews the evidence behind the finding
uv run petai explain TASK-0002    # why it ran when it did, which model, every transition
uv run petai lineage OBS-0003     # provenance back to raw output, execution and task
uv run petai metrics             # queue waits, fairness, tokens, retries, denials
uv run petai export              # Obsidian-compatible notes
```

Built-in task types: `recon.port_scan` (nmap; XML parsed in Python), `agent.investigate` (a loop of model reasoning, a policy-checked command and evidence-cited observations), `review.finding`, `report.draft`.

## Models and workloads

| Workload | Model | Effort |
| --- | --- | --- |
| Investigations, scan follow-up triage, and investigation subtasks (`agent.investigate`) | `claude-opus-4-6` | `high`, adaptive thinking |
| Evidence-based finding reviews (`review.finding`) | `claude-opus-4-6` | `high`, adaptive thinking |
| Report drafting (`report.draft`, when findings exist and `use_model` is true) | `claude-opus-4-6` | `high`, adaptive thinking |

These are the only built-in tasks that call an LLM. Port scanning and XML parsing, scheduling, routing, resource limits, policy and approval checks, evidence integrity checks, and exports are deterministic. A report with no findings, or with `use_model` set to false, is assembled in Python.

Every reasoning job uses the scalar `model` and `effort` settings under `[providers.claude]` in `petai.toml`. Claude uses the native Claude Code login. Reviews run in fresh sessions using the finding and its evidence.

A reasoning task waits when Claude is busy, paused, or unavailable. `run --fake` uses the scripted provider for all reasoning jobs during a dry run. Deterministic handlers run directly without model calls.

The configured provider is always enabled. PETAI imposes no per-invocation timeout on Claude calls; existing `enabled` and provider `timeout_s` settings are ignored and can be removed. Explicit task deadlines, cancellation, and command execution timeouts still apply.

PETAI sends context without token budgets, excerpt truncation, or observation/execution count caps, and captures full command output. Claude SDK calls have no PETAI turn cap. The SDK and model's own limits still apply. Legacy `context_token_budget` and `max_output_bytes` settings are ignored and can be removed. Command output is collected in memory before being stored as an artifact.

`slots` limits simultaneous calls. Ordinary provider failures use the task's retry budget. Rate-limit responses, exhausted quotas, and authentication errors pause the provider. Legacy `circuit_breaker_failures` and `circuit_breaker_cooldown_s` settings are ignored and can be removed; existing circuit-breaker pauses are cleared when the workspace opens.

Model and effort are included in the invocation context artifacts and the events shown by `petai explain`. Metrics group invocations by model. `petai init` writes these defaults for new workspaces. Existing databases migrate automatically when opened, preserving tasks, invocation records, evidence, and the event journal. For an older configuration, remove `provider_order`, `[task_providers]`, and other provider sections, and replace the `models` map with `model = "claude-opus-4-6"` under `[providers.claude]`.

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
- On restart, any orphaned non-idempotent command goes to `dead_letter` instead of being re-run.
- Not yet built: adaptive (AIMD) concurrency, usage-aware admission, OpenTelemetry export, Claude session resume across invocations.
