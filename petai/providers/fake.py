"""Deterministic scripted provider for tests and dry runs."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

from ..models import ModelRequest, ModelResponse, ProviderError

Responder = Callable[[ModelRequest], Any]


class FakeProvider:
    name = "fake"
    supports_resume = True

    def __init__(self, responder: Responder | None = None, delay_s: float = 0.0):
        self.responder = responder or (lambda req: {"observations": [], "actions": [], "done": True})
        self.delay_s = delay_s
        self.calls: list[ModelRequest] = []
        self.active = 0
        self.max_active = 0

    async def invoke(self, request: ModelRequest) -> ModelResponse:
        self.calls.append(request)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            out = self.responder(request)
            if isinstance(out, ProviderError):
                raise out
            text = out if isinstance(out, str) else json.dumps(out)
            return ModelResponse(
                text=text,
                session_id=f"fake-{request.task_id}",
                input_tokens=len(request.prompt) // 4,
                output_tokens=len(text) // 4,
            )
        finally:
            self.active -= 1
