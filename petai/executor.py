"""Executor / process governor: runs approved argv (never a shell) and records
stdout/stderr as immutable artifacts with execution provenance."""

from __future__ import annotations

import asyncio
import os
import signal
import time
from dataclasses import dataclass

from .artifacts import ArtifactStore
from .db import Database, dumps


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
    def __init__(self, db: Database, artifacts: ArtifactStore, max_output_bytes: int):
        self.db = db
        self.artifacts = artifacts
        self.max_output_bytes = max_output_bytes

    def record_denied(
        self, *, task_id: str, engagement_id: str, target_id: str | None, argv: list[str], purpose: str, reason: str
    ) -> str:
        with self.db:
            ex_id = self.db.next_id("EXEC")
            self.db.execute(
                "INSERT INTO executions(id, task_id, engagement_id, target_id, argv, purpose, status,"
                " error, created_at) VALUES (?,?,?,?,?,?,'denied',?,?)",
                (ex_id, task_id, engagement_id, target_id, dumps(argv), purpose, reason, time.time()),
            )
            self.db.event(
                "policy.denied",
                {"execution": ex_id, "argv": argv, "reason": reason},
                task_id=task_id,
                engagement_id=engagement_id,
            )
        return ex_id

    async def run(
        self,
        *,
        task_id: str,
        engagement_id: str,
        target_id: str | None,
        argv: list[str],
        purpose: str,
        timeout_s: float,
    ) -> ExecResult:
        with self.db:
            ex_id = self.db.next_id("EXEC")
            self.db.execute(
                "INSERT INTO executions(id, task_id, engagement_id, target_id, argv, purpose, status,"
                " created_at) VALUES (?,?,?,?,?,?,'requested',?)",
                (ex_id, task_id, engagement_id, target_id, dumps(argv), purpose, time.time()),
            )
            self.artifacts.add_node(ex_id, "execution", engagement_id, {"argv": argv, "purpose": purpose})
            self.artifacts.link(task_id, ex_id, "performed")
        start = time.time()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        with self.db:
            self.db.execute(
                "UPDATE executions SET status='running', pid=?, started_at=? WHERE id=?", (proc.pid, start, ex_id)
            )
            self.db.event(
                "exec.started",
                {"execution": ex_id, "pid": proc.pid, "argv": argv},
                task_id=task_id,
                engagement_id=engagement_id,
            )
        status, error = "completed", None
        try:
            async with asyncio.timeout(timeout_s):
                out, err = await asyncio.gather(self._read(proc.stdout), self._read(proc.stderr))
                await proc.wait()
        except TimeoutError:
            self._kill(proc)
            await proc.wait()
            out, err, status, error = b"", b"", "killed", f"deadline {timeout_s}s exceeded"
        except asyncio.CancelledError:
            self._kill(proc)
            await proc.wait()
            with self.db:
                self.db.execute(
                    "UPDATE executions SET status='killed', finished_at=?, error=? WHERE id=?",
                    (time.time(), "cancelled", ex_id),
                )
            raise
        truncated = len(out) >= self.max_output_bytes or len(err) >= self.max_output_bytes
        stdout_art = self.artifacts.put(
            out,
            type="command_output",
            engagement_id=engagement_id,
            producer_id=ex_id,
            target_id=target_id,
            extra={"stream": "stdout", "truncated": truncated},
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
            self.db.execute(
                "UPDATE executions SET status=?, exit_code=?, finished_at=?, stdout_artifact=?,"
                " stderr_artifact=?, error=? WHERE id=?",
                (status, proc.returncode, time.time(), stdout_art, stderr_art, error, ex_id),
            )
            self.db.event(
                "exec.finished",
                {"execution": ex_id, "status": status, "exit_code": proc.returncode, "duration_ms": dur},
                task_id=task_id,
                engagement_id=engagement_id,
            )
        return ExecResult(ex_id, status, proc.returncode, stdout_art, stderr_art, dur, error)

    async def _read(self, stream: asyncio.StreamReader) -> bytes:
        chunks, total = [], 0
        while chunk := await stream.read(65536):
            if total < self.max_output_bytes:
                chunks.append(chunk[: self.max_output_bytes - total])
            total += len(chunk)
        return b"".join(chunks)

    @staticmethod
    def _kill(proc: asyncio.subprocess.Process) -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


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
