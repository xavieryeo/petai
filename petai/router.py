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
        self.provider = config.provider
        self.providers = {name: pc.model_copy(deep=True) for name, pc in config.providers.items()}
        self.available = set(available)  # providers with a registered adapter

    def candidates(self) -> list[Route]:
        provider = self.provider
        pc = self.providers.get(provider)
        if provider not in self.available or pc is None:
            return []
        return [Route(provider, pc.model, pc.effort)]
