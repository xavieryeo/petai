"""Provider abstraction and construction of configured adapters."""

from __future__ import annotations

from .base import Provider
from .claude import ClaudeAgentProvider
from .fake import FakeProvider
from .openai import OpenAIProvider
from .registry import ProviderFactory


def build_providers(names: list[str], configs=None) -> dict[str, Provider]:
    return {name: factory() for name, factory in provider_factories(names, configs).items()}


def provider_factories(names: list[str], configs=None) -> dict[str, ProviderFactory]:
    factories: dict[str, ProviderFactory] = {}
    for name in names:
        if name == "claude":
            factories[name] = ClaudeAgentProvider
        elif name == "fake":
            factories[name] = FakeProvider
        elif name == "openai":
            config = configs[name]
            factories[name] = lambda config=config: OpenAIProvider(config)
        else:
            message = f"unknown provider {name!r}"
            raise ValueError(message)
    return factories
