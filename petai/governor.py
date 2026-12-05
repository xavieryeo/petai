"""Resource governor: concurrency slots, provider admission and circuit breakers.

Independent of both the scheduler (which asks) and the workers (which consume).
Provider limits are subordinate to the global limit: one reasoning job takes a
global slot, a provider slot and a per-target slot simultaneously.
"""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field

from .config import Config
from .db import Database


@dataclass(frozen=True)
class Grant:
    kind: str  # reasoning | process | none
    target_id: str | None
    provider: str | None = None
    service: str | None = None


@dataclass
class ResourceGovernor:
    config: Config
    db: Database
    reasoning: int = 0
    processes: int = 0
    by_provider: Counter = field(default_factory=Counter)
    reasoning_by_target: Counter = field(default_factory=Counter)
    process_by_target: Counter = field(default_factory=Counter)
    process_by_service: Counter = field(default_factory=Counter)

    # -- admission --------------------------------------------------------
    def can_reason(self, target_id: str | None, provider: str) -> tuple[bool, str]:
        c = self.config.concurrency
        if self.reasoning >= c.global_reasoning:
            return False, "global reasoning slots full"
        if target_id and self.reasoning_by_target[target_id] >= c.reasoning_per_target:
            return False, "target reasoning slots full"
        pc = self.config.providers.get(provider)
        if pc is None or not pc.enabled:
            return False, f"provider {provider} disabled"
        if self.by_provider[provider] >= pc.slots:
            return False, f"provider {provider} slots full"
        paused, why = self.provider_paused(provider)
        if paused:
            return False, f"provider {provider} paused: {why}"
        return True, "ok"

    def can_exec(self, target_id: str | None, service: str | None = None) -> tuple[bool, str]:
        c = self.config.concurrency
        if self.processes >= c.process_slots:
            return False, "process slots full"
        if target_id and self.process_by_target[target_id] >= c.processes_per_target:
            return False, "target process slots full"
        if service and c.processes_per_service and self.process_by_service[service] >= c.processes_per_service:
            return False, f"service {service} process slots full"
        return True, "ok"

    def acquire_reasoning(self, target_id: str | None, provider: str) -> Grant:
        ok, why = self.can_reason(target_id, provider)
        if not ok:
            raise RuntimeError(why)
        self.reasoning += 1
        self.by_provider[provider] += 1
        if target_id:
            self.reasoning_by_target[target_id] += 1
        return Grant("reasoning", target_id, provider)

    def acquire_process(self, target_id: str | None, service: str | None = None) -> Grant:
        ok, why = self.can_exec(target_id, service)
        if not ok:
            raise RuntimeError(why)
        self.processes += 1
        if target_id:
            self.process_by_target[target_id] += 1
        if service:
            self.process_by_service[service] += 1
        return Grant("process", target_id, service=service)

    def release(self, grant: Grant) -> None:
        if grant.kind == "reasoning":
            self.reasoning -= 1
            self.by_provider[grant.provider] -= 1
            if grant.target_id:
                self.reasoning_by_target[grant.target_id] -= 1
        elif grant.kind == "process":
            self.processes -= 1
            if grant.target_id:
                self.process_by_target[grant.target_id] -= 1
            if grant.service:
                self.process_by_service[grant.service] -= 1

    def snapshot(self) -> dict:
        return {"reasoning": self.reasoning, "processes": self.processes, "by_provider": dict(self.by_provider)}

    # -- provider health ---------------------------------------------------
    def provider_paused(self, provider: str) -> tuple[bool, str]:
        row = self.db.one("SELECT paused_until, pause_reason FROM provider_state WHERE provider=?", (provider,))
        if row and row["paused_until"] and row["paused_until"] > time.time():
            return True, row["pause_reason"] or ""
        return False, ""

    def pause_provider(self, provider: str, seconds: float, reason: str) -> None:
        until = time.time() + seconds
        with self.db:
            self.db.execute(
                "INSERT INTO provider_state(provider, paused_until, pause_reason) VALUES (?,?,?) "
                "ON CONFLICT(provider) DO UPDATE SET paused_until=excluded.paused_until,"
                " pause_reason=excluded.pause_reason",
                (provider, until, reason),
            )
            self.db.event("provider.paused", {"provider": provider, "until": until, "reason": reason})

    def record_success(self, provider: str) -> None:
        self.db.execute(
            "INSERT INTO provider_state(provider, consecutive_failures) VALUES (?,0) "
            "ON CONFLICT(provider) DO UPDATE SET consecutive_failures=0",
            (provider,),
        )

    def record_failure(self, provider: str, kind: str, retry_after_s: float | None) -> None:
        """Distinguish transient throttling from exhausted allowance / auth problems."""
        pc = self.config.providers[provider]
        if kind == "quota_exhausted":
            # Do not hammer an exhausted subscription; wait for the reset.
            self.pause_provider(provider, retry_after_s or 3600, "usage allowance exhausted")
            return
        if kind == "auth":
            self.pause_provider(provider, 10 * 365 * 86400, "authentication required (petai provider resume)")
            return
        if kind == "rate_limited":
            self.pause_provider(provider, retry_after_s or 60, "throttled")
        with self.db:
            self.db.execute(
                "INSERT INTO provider_state(provider, consecutive_failures) VALUES (?,1) "
                "ON CONFLICT(provider) DO UPDATE SET consecutive_failures=consecutive_failures+1",
                (provider,),
            )
            n = self.db.one("SELECT consecutive_failures FROM provider_state WHERE provider=?", (provider,))[
                "consecutive_failures"
            ]
        if n >= pc.circuit_breaker_failures:
            self.pause_provider(provider, pc.circuit_breaker_cooldown_s, f"circuit open after {n} consecutive failures")

    def resume_provider(self, provider: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE provider_state SET paused_until=NULL, pause_reason=NULL,"
                " consecutive_failures=0 WHERE provider=?",
                (provider,),
            )
            self.db.event("provider.resumed", {"provider": provider})
