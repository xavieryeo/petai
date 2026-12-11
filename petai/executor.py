"""Executor / process governor: runs authorized argv (never a shell) and records
stdout/stderr as immutable artifacts with execution provenance."""

from __future__ import annotations

import asyncio
import os
import signal
import time
from contextlib import suppress
from dataclasses import dataclass

from .artifacts import ArtifactStore
from .authorization import AuthorizationDenied, AuthorizedExecution, ExecutionAuthorization
from .db import Database
from .orm import Execution
from .secrets import SecretStore, SecretsError


@dataclass
class ExecResult:
    execution_id: str
    status: str
    exit_code: int | None
    stdout_artifact: str | None
    stderr_artifact: str | None
    duration_ms: int
    error: str | None = None


class Executor:
    def __init__(
        self,
        db: Database,
        artifacts: ArtifactStore,
        authorization: ExecutionAuthorization,
        secrets: SecretStore | None = None,
    ):
        self.db = db
        self.artifacts = artifacts
        self.authorization = authorization
        self.secrets = secrets or SecretStore(None)
        self._processes: dict[int, asyncio.subprocess.Process] = {}

    def record_denied(
        self, *, task_id: str, engagement_id: str, target_id: str | None, argv: list[str], purpose: str, reason: str
    ) -> str:
        with self.db:
            ex_id = self.db.next_id("EXEC")
            self.db.session.add(
                Execution(
                    id=ex_id,
                    task_id=task_id,
                    engagement_id=engagement_id,
                    target_id=target_id,
                    argv=argv,
                    purpose=purpose,
                    status="denied",
                    error=reason,
                    created_at=time.time(),
                )
            )
            self.db.event(
                "policy.denied",
                {"execution": ex_id, "argv": argv, "reason": reason},
                task_id=task_id,
                engagement_id=engagement_id,
            )
        return ex_id

    async def run(self, request: AuthorizedExecution) -> ExecResult:
        self.authorization.revalidate(request)
        task_id, engagement_id, target_id = request.task_id, request.engagement_id, request.target_id
        job = request.job
        argv, purpose, timeout_s = job.argv, job.purpose, job.timeout_s
        because, prompted_by = job.because, job.prompted_by
        # Splice secret values in now, after authority is revalidated and before
        # anything is recorded, so a vanished credential leaves no execution row.
        # `argv` keeps the ${secret:...} placeholders everywhere it is stored;
        # `resolved` holds real values and reaches only the child process.
        try:
            resolved, used_secrets = self.secrets.resolve(argv)
        except SecretsError as exc:
            raise AuthorizationDenied(f"secret resolution failed: {exc}") from exc
        with self.db:
            self.authorization.consume(request)
            ex_id = self.db.next_id("EXEC")
            self.db.session.add(
                Execution(
                    id=ex_id,
                    task_id=task_id,
                    engagement_id=engagement_id,
                    target_id=target_id,
                    argv=argv,
                    purpose=purpose,
                    because=because,
                    status="requested",
                    created_at=time.time(),
                )
            )
            meta = {"argv": argv, "purpose": purpose}
            if because:
                meta["because"] = because
            self.artifacts.add_node(ex_id, "execution", engagement_id, meta)
            self.artifacts.link(task_id, ex_id, "performed")
            for ref in prompted_by:
                self.artifacts.link(ex_id, ref, "prompted_by")
        start = time.time()
        proc = None
        cancelled = False
        status, error = "completed", None
        # Keep ownership if cancellation arrives while asyncio is spawning.
        spawn = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *resolved,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        )
        try:
            try:
                proc = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                proc = await spawn
                raise
            self._processes[proc.pid] = proc
            with self.db:
                self._set(ex_id, status="running", pid=proc.pid, started_at=start)
                self.db.event(
                    "exec.started",
                    {"execution": ex_id, "pid": proc.pid, "argv": argv},
                    task_id=task_id,
                    engagement_id=engagement_id,
                )
            output = asyncio.create_task(proc.communicate())
            try:
                async with asyncio.timeout(timeout_s):
                    out, err = await asyncio.shield(output)
            except (TimeoutError, asyncio.CancelledError) as exc:
                cancelled = isinstance(exc, asyncio.CancelledError)
                self._kill(proc)
                out, err = await output
                status, error = "killed", "cancelled" if cancelled else f"deadline {timeout_s}s exceeded"
        except BaseException as exc:
            if proc is not None:
                self._kill(proc)
                await proc.communicate()
            with self.db:
                self._set(
                    ex_id,
                    status="killed" if isinstance(exc, asyncio.CancelledError) else "failed",
                    finished_at=time.time(),
                    error=str(exc) or "cancelled",
                )
            raise
        finally:
            if proc is not None:
                self._processes.pop(proc.pid, None)
        # Redact any resolved secret that the command echoed back, so a value
        # never lands in an artifact (and so never in context or an export).
        out = self.secrets.redact(out, used_secrets)
        err = self.secrets.redact(err, used_secrets)
        stdout_art = self.artifacts.put(
            out,
            type="command_output",
            engagement_id=engagement_id,
            producer_id=ex_id,
            target_id=target_id,
            extra={"stream": "stdout"},
        )
        stderr_art = (
            self.artifacts.put(
                err,
                type="command_output",
                engagement_id=engagement_id,
                producer_id=ex_id,
                target_id=target_id,
                extra={"stream": "stderr"},
            )
            if err
            else None
        )
        if status == "completed" and proc.returncode != 0:
            status = "failed"
        dur = int((time.time() - start) * 1000)
        with self.db:
            self._set(
                ex_id,
                status=status,
                exit_code=proc.returncode,
                finished_at=time.time(),
                stdout_artifact=stdout_art,
                stderr_artifact=stderr_art,
                error=error,
            )
            self.db.event(
                "exec.finished",
                {"execution": ex_id, "status": status, "exit_code": proc.returncode, "duration_ms": dur},
                task_id=task_id,
                engagement_id=engagement_id,
            )
        if cancelled:
            raise asyncio.CancelledError
        return ExecResult(ex_id, status, proc.returncode, stdout_art, stderr_art, dur, error)

    def _set(self, execution_id: str, **values: object) -> None:
        execution = self.db.session.get(Execution, execution_id)
        for name, value in values.items():
            setattr(execution, name, value)

    async def aclose(self) -> None:
        processes = list(self._processes.values())
        for proc in processes:
            self._kill(proc)
        await asyncio.gather(*(proc.wait() for proc in processes))
        self._processes.clear()

    @staticmethod
    def _kill(proc: asyncio.subprocess.Process) -> None:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
