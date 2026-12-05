"""Engineering defaults. All limits are starting hypotheses, not benchmarked optima."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from .models import ReasoningEffort


class Concurrency(BaseModel):
    # Cap on how many targets are worked at once. 0 = unlimited. A new target is
    # admitted only when an already-active one finishes (all its tasks terminal).
    active_targets: int = 3
    global_reasoning: int = 3
    reasoning_per_target: int = 2
    process_slots: int = 4
    processes_per_target: int = 2
    # Hard cap on concurrent probes against the same host:port. 0 = unlimited.
    processes_per_service: int = 1


class ProviderConfig(BaseModel):
    enabled: bool = True
    slots: int = 2
    model: str = "claude-opus-4-6"
    effort: ReasoningEffort = "high"
    circuit_breaker_failures: int = 3
    circuit_breaker_cooldown_s: float = 120
    timeout_s: float = 600


class SchedulerConfig(BaseModel):
    aging_per_minute: float = 5.0  # priority points gained per minute waiting
    lease_s: float = 60.0
    tick_s: float = 1.0


class Config(BaseModel):
    concurrency: Concurrency = Field(default_factory=Concurrency)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    # Every reasoning job uses this provider; fake is reserved for dry runs/tests.
    provider: Literal["claude", "fake"] = "claude"
    providers: dict[Literal["claude", "fake"], ProviderConfig] = Field(
        default_factory=lambda: {"claude": ProviderConfig()}
    )
    max_output_bytes: int = 50 * 1024 * 1024
    context_token_budget: int = 12000

    @classmethod
    def load(cls, path: Path | None) -> "Config":
        if path and path.exists():
            return cls.model_validate(tomllib.loads(path.read_text()))
        return cls()

    def to_toml(self) -> str:
        """Serialize to TOML. Single source of truth: the class defaults."""
        lines = ["# PETAI configuration. These are engineering defaults, not provider limits.", ""]
        d = self.model_dump()
        # Top-level scalars first.
        for key in ("provider", "context_token_budget", "max_output_bytes"):
            lines.append(f"{key} = {_toml_val(d[key])}")
        # Sections.
        for section in ("concurrency", "scheduler"):
            lines += ["", f"[{section}]"]
            for k, v in d[section].items():
                lines.append(f"{k} = {_toml_val(v)}")
        for name, prov in d["providers"].items():
            lines += ["", f"[providers.{name}]"]
            for k, v in prov.items():
                lines.append(f"{k} = {_toml_val(v)}")
        lines.append("")
        return "\n".join(lines)


def _toml_val(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return f'"{v}"'
    if isinstance(v, (int, float)):
        return str(v)
    return str(v)
