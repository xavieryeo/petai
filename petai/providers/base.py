from __future__ import annotations

from typing import Protocol

from ..models import ModelRequest, ModelResponse


class Provider(Protocol):
    name: str
    supports_resume: bool

    async def invoke(self, request: ModelRequest) -> ModelResponse:
        """Run one bounded reasoning invocation. Raise ProviderError on failure."""
        ...
