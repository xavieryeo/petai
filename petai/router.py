"""Resolve the shared model configuration for every reasoning job."""

from __future__ import annotations

from dataclasses import dataclass

from .config import Config
from .models import ReasoningEffort


@dataclass(frozen=True)
class Route:
    provider: str
    model: str
    effort: ReasoningEffort


class ModelRouter:
    def __init__(self, config: Config, available: set[str]):
        self.config = config
        self.available = available  # providers with a registered adapter

    def candidates(self) -> list[Route]:
        provider = self.config.provider
        pc = self.config.providers.get(provider)
        if provider not in self.available or pc is None or not pc.enabled:
            return []
        return [Route(provider, pc.model, pc.effort)]
