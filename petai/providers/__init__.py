"""Provider abstraction and construction of configured adapters."""

from __future__ import annotations

from .base import Provider
from .claude import ClaudeAgentProvider
from .fake import FakeProvider


def build_providers(names: list[str]) -> dict[str, Provider]:
    providers: dict[str, Provider] = {}
    for name in names:
        if name == "claude":
            providers[name] = ClaudeAgentProvider()
        elif name == "fake":
            providers[name] = FakeProvider()
        else:
            raise ValueError(f"unknown provider {name!r}")
    return providers
