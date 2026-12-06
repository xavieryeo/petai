"""Resource governor: concurrency slots, provider admission and provider pauses.

Independent of both the scheduler (which asks) and the workers (which consume).
Provider limits are subordinate to the global limit: one reasoning job takes a
global slot, a provider slot and a per-target slot simultaneously.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import Protocol

from .config import Concurrency, ProviderConfig


class ProviderAvailability(Protocol):
    def provider_paused(self, provider: str) -> tuple[bool, str]: ...


@dataclass(frozen=True)
class Grant:
    kind: str  # reasoning | process | none
    target_id: str | None
    provider: str | None = None
    service: str | None = None
    token: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass
class ResourceGovernor:
    concurrency: Concurrency
    providers: dict[str, ProviderConfig]
    provider_state: ProviderAvailability
    _grants: dict[str, Grant] = field(default_factory=dict, init=False)
    reasoning: int = 0
    processes: int = 0
    by_provider: Counter = field(default_factory=Counter)
    reasoning_by_target: Counter = field(default_factory=Counter)
    process_by_target: Counter = field(default_factory=Counter)
    process_by_service: Counter = field(default_factory=Counter)

    # -- admission --------------------------------------------------------
    def can_reason(self, target_id: str | None, provider: str) -> tuple[bool, str]:
        c = self.concurrency
        if self.reasoning >= c.global_reasoning:
            return False, "global reasoning slots full"
        if target_id and self.reasoning_by_target[target_id] >= c.reasoning_per_target:
            return False, "target reasoning slots full"
        pc = self.providers.get(provider)
        if pc is None:
            return False, f"provider {provider} not configured"
        if self.by_provider[provider] >= pc.slots:
            return False, f"provider {provider} slots full"
        paused, why = self.provider_state.provider_paused(provider)
        if paused:
            return False, f"provider {provider} paused: {why}"
        return True, "ok"

    def can_exec(self, target_id: str | None, service: str | None = None) -> tuple[bool, str]:
        c = self.concurrency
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
        grant = Grant("reasoning", target_id, provider)
        self._grants[grant.token] = grant
        return grant

    def acquire_process(self, target_id: str | None, service: str | None = None) -> Grant:
        ok, why = self.can_exec(target_id, service)
        if not ok:
            raise RuntimeError(why)
        self.processes += 1
        if target_id:
            self.process_by_target[target_id] += 1
        if service:
            self.process_by_service[service] += 1
        grant = Grant("process", target_id, service=service)
        self._grants[grant.token] = grant
        return grant

    def release(self, grant: Grant) -> None:
        if grant.kind == "none":
            return
        if self._grants.get(grant.token) is not grant:
            message = "grant is foreign or already released"
            raise ValueError(message)
        del self._grants[grant.token]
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
