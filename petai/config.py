"""Engineering defaults. All limits are starting hypotheses, not benchmarked optima."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Literal

import tomli_w
from pydantic import BaseModel, Field

from .models import ReasoningEffort


class Concurrency(BaseModel):
    # Cap on how many targets are worked at once. 0 = unlimited. A new target is
    # admitted only when an already-active one finishes (all its tasks terminal).
    active_targets: int = 3
    global_reasoning: int = 6
    reasoning_per_target: int = 2
    process_slots: int = 6
    processes_per_target: int = 2
    # Hard cap on concurrent probes against the same host:port. 0 = unlimited.
    # Prevents DOS-ing a service
    processes_per_service: int = 1


class ProviderConfig(BaseModel):
    slots: int = 6
    model: str = "claude-opus-4-6"
    effort: ReasoningEffort = "high"
    base_url: str = "https://api.openai.com/v1"
    api_key: str | None = None
    api_key_env: str = "OPENAI_API_KEY"
    timeout_s: float = 300.0
    fallback: str | None = None


class SchedulerConfig(BaseModel):
    aging_per_minute: float = 5.0  # priority points gained per minute waiting
    lease_s: float = 60.0
    tick_s: float = 1.0


class ContextConfig(BaseModel):
    max_artifact_chars: int = 8_000
    max_total_output_chars: int = 60_000
    max_shared_observations: int = 50


class Config(BaseModel):
    concurrency: Concurrency = Field(default_factory=Concurrency)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    # Every reasoning job uses this provider; fake is reserved for dry runs/tests.
    provider: Literal["claude", "fake", "openai"] = "claude"
    providers: dict[Literal["claude", "fake", "openai"], ProviderConfig] = Field(
        default_factory=lambda: {"claude": ProviderConfig()}
    )

    @classmethod
    def load(cls, path: Path | None) -> "Config":
        if path and path.exists():
            return cls.model_validate(tomllib.loads(path.read_text()))
        return cls()

    def to_toml(self) -> str:
        """Serialize to TOML. Single source of truth: the class defaults."""
        return tomli_w.dumps(self.model_dump(exclude_none=True))
