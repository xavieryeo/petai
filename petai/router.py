"""Resolve the shared model configuration for every reasoning job."""

from __future__ import annotations

from dataclasses import dataclass

from .config import Config
from .models import ReasoningEffort, ReasonJob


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

    def candidates(self, job: ReasonJob | None = None) -> list[Route]:
        provider = (job.provider if job else None) or self.provider
        pc = self.providers.get(provider)
        if pc is None:
            return []
        routes = []
        if provider in self.available:
            model = (job.model if job else None) or pc.model
            routes.append(Route(provider, model, pc.effort))
        if pc.fallback and pc.fallback != provider and pc.fallback in self.available:
            fallback = self.providers[pc.fallback]
            routes.append(Route(pc.fallback, fallback.model, fallback.effort))
        return routes
