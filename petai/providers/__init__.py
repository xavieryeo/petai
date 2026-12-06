"""Provider abstraction and construction of configured adapters."""

from __future__ import annotations

from .base import Provider
from .claude import ClaudeAgentProvider
from .fake import FakeProvider
from .registry import ProviderFactory


def build_providers(names: list[str]) -> dict[str, Provider]:
    return {name: factory() for name, factory in provider_factories(names).items()}


def provider_factories(names: list[str]) -> dict[str, ProviderFactory]:
    factories: dict[str, ProviderFactory] = {}
    for name in names:
        if name == "claude":
            factories[name] = ClaudeAgentProvider
        elif name == "fake":
            factories[name] = FakeProvider
        else:
            raise ValueError(f"unknown provider {name!r}")
    return factories
