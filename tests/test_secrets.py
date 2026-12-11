"""Secrets: a value reaches only the child process -- never argv as stored, the
journal, an artifact, or model context -- and a host-bound credential cannot be
sent to a host outside its binding."""

import asyncio

import pytest
from conftest import make_case, scope

from petai.authorization import AuthorizationDenied, ExecutionAuthorization
from petai.executor import Executor
from petai.models import ExecJob, TaskSpec, TaskState
from petai.policy import PolicyEngine, Scope
from petai.secrets import SecretsError, SecretStore


def write(tmp_path, text):
    path = tmp_path / "secrets.toml"
    path.write_text(text)
    return path


# -- parsing ----------------------------------------------------------------


def test_bare_and_table_forms(tmp_path):
    store = SecretStore(
        write(
            tmp_path,
            'smb_guest = "guest"\n'
            '[elk_pass]\nvalue = "synthetic-test-pw"\nhosts = ["192.168.193.155"]\nhint = "elastic superuser"\n',
        )
    )
    listing = {e["name"]: e for e in store.listing()}
    assert listing["smb_guest"]["hosts"] == []
    assert listing["elk_pass"]["hosts"] == ["192.168.193.155"]
    assert listing["elk_pass"]["hint"] == "elastic superuser"
    # Values never appear in the listing the operator or model would see.
    assert "synthetic-test-pw" not in str(listing)


def test_unknown_key_and_missing_value_rejected(tmp_path):
    with pytest.raises(SecretsError):
        SecretStore(write(tmp_path, '[k]\nvalue = "v"\nhost = ["a"]\n')).listing()
    with pytest.raises(SecretsError):
        SecretStore(write(tmp_path, '[k]\nhosts = ["a"]\n')).listing()


def test_missing_file_is_empty(tmp_path):
    assert SecretStore(tmp_path / "nope.toml").listing() == []
    assert SecretStore(None).context_entries() == []


def test_malformed_file_reads_as_unavailable_for_the_model(tmp_path):
    store = SecretStore(write(tmp_path, "this is = = not toml"))
    assert store.context_entries() == []  # swallowed for context
    with pytest.raises(SecretsError):  # surfaced for the operator
        store.listing()


# -- resolution and redaction ----------------------------------------------


def test_resolve_replaces_only_placeholders(tmp_path):
    store = SecretStore(write(tmp_path, 'pw = "s3cr3t"\n'))
    resolved, used = store.resolve(["curl", "-u", "elastic:${secret:pw}", "https://10.0.0.5"])
    assert resolved == ["curl", "-u", "elastic:s3cr3t", "https://10.0.0.5"]
    assert used == [("pw", "s3cr3t")]


def test_resolve_missing_name_raises(tmp_path):
    store = SecretStore(write(tmp_path, 'pw = "x"\n'))
    with pytest.raises(SecretsError):
        store.resolve(["echo", "${secret:absent}"])


def test_redact_removes_value_from_output(tmp_path):
    store = SecretStore(write(tmp_path, 'pw = "s3cr3t"\n'))
    redacted = store.redact(b"login s3cr3t ok", [("pw", "s3cr3t")])
    assert b"s3cr3t" not in redacted
    assert "«pw»".encode() in redacted


# -- host binding -----------------------------------------------------------


def test_binding_allows_bound_host_and_blocks_others(tmp_path):
    store = SecretStore(write(tmp_path, '[pw]\nvalue = "x"\nhosts = ["10.0.0.0/24"]\n'))
    policy = PolicyEngine(Scope(include=["10.0.0.0/24", "10.9.0.0/24"]))
    assert store.check(["curl", "https://10.0.0.5", "-u", "a:${secret:pw}"], policy).allowed
    denied = store.check(["curl", "https://10.9.0.9", "-u", "a:${secret:pw}"], policy)
    assert not denied.allowed and "not permitted" in denied.reason


def test_bound_secret_needs_a_host(tmp_path):
    store = SecretStore(write(tmp_path, '[pw]\nvalue = "x"\nhosts = ["10.0.0.5"]\n'))
    policy = PolicyEngine(Scope(include=["10.0.0.0/24"]))
    denied = store.check(["echo", "${secret:pw}"], policy)
    assert not denied.allowed and "names no host" in denied.reason


def test_unbound_secret_usable_anywhere_in_scope(tmp_path):
    store = SecretStore(write(tmp_path, 'pw = "x"\n'))
    policy = PolicyEngine(Scope(include=["10.0.0.0/24"]))
    assert store.check(["curl", "https://10.0.0.5", "a:${secret:pw}"], policy).allowed


def test_unknown_name_denies(tmp_path):
    store = SecretStore(write(tmp_path, 'pw = "x"\n'))
    policy = PolicyEngine(Scope(include=["10.0.0.0/24"]))
    denied = store.check(["echo", "${secret:absent}"], policy)
    assert not denied.allowed and "not in secrets file" in denied.reason


# -- end to end through the executor ----------------------------------------


def prepare(case, job, secrets_path):
    eid = case.create_engagement("test", scope())
    tid = case.tasks.create(eid, TaskSpec(type="test.noop", objective="test"))
    case.tasks.transition(tid, TaskState.READY, pending_job=job.model_dump())
    case.tasks.transition(tid, TaskState.RUNNING)
    store = SecretStore(secrets_path)
    authorization = ExecutionAuthorization(case.db, case.tasks, case.engagements, store)
    return eid, tid, authorization, Executor(case.db, case.artifacts, authorization, store)


def test_value_reaches_process_but_not_the_record(tmp_path):
    case, _ = make_case(tmp_path)
    secrets = write(tmp_path, '[pw]\nvalue = "s3cr3t"\nhosts = ["10.0.0.7"]\n')
    # printf echoes the resolved secret to stdout; redaction must scrub it.
    job = ExecJob(argv=["printf", "%s", "to-10.0.0.7-${secret:pw}"], purpose="t")
    _, tid, authorization, executor = prepare(case, job, secrets)
    res = asyncio.run(executor.run(authorization.authorize(tid, job)))
    assert res.status == "completed"

    row = case.db.one("SELECT argv FROM executions WHERE id = ?", (res.execution_id,))
    assert "${secret:pw}" in row["argv"] and "s3cr3t" not in row["argv"]
    events = case.db.all("SELECT data FROM events")
    assert all("s3cr3t" not in e["data"] for e in events)
    assert "s3cr3t" not in case.artifacts.read_text(res.stdout_artifact)
    assert "«pw»" in case.artifacts.read_text(res.stdout_artifact)


def test_executor_denies_secret_bound_to_another_host(tmp_path):
    case, _ = make_case(tmp_path)
    secrets = write(tmp_path, '[pw]\nvalue = "x"\nhosts = ["10.9.9.9"]\n')
    job = ExecJob(argv=["curl", "https://10.0.0.7", "-u", "a:${secret:pw}"], purpose="t")
    _, tid, authorization, _ = prepare(case, job, secrets)
    with pytest.raises(AuthorizationDenied):
        authorization.authorize(tid, job)


def test_credential_added_mid_run_is_picked_up(tmp_path):
    case, _ = make_case(tmp_path)
    secrets = tmp_path / "secrets.toml"
    secrets.write_text("")  # empty at first: reference is unknown
    job = ExecJob(argv=["printf", "%s", "${secret:pw}"], purpose="t")
    _, tid, authorization, executor = prepare(case, job, secrets)
    assert not authorization.check(case.tasks.get(tid), job).allowed
    # Operator discovers the credential and appends it; no restart.
    secrets.write_text('pw = "found"\n')
    res = asyncio.run(executor.run(authorization.authorize(tid, job)))
    assert res.status == "completed"
