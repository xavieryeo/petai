"""Deterministic scripted provider for tests and dry runs."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

from ..models import ModelRequest, ModelResponse, ProviderError

Responder = Callable[[ModelRequest], Any]


class FakeProvider:
    name = "fake"
    supports_resume = True

    def __init__(self, responder: Responder | None = None, delay_s: float = 0.0):
        self.responder = responder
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
            if self.responder:
                out = self.responder(request)
            elif request.response_schema and "next_action" in request.response_schema.get("required", []):
                out = {"observations": [], "next_action": {"type": "done", "summary": "Dry run complete"}}
            elif request.response_schema and "verdict" in request.response_schema.get("required", []):
                out = {"verdict": "uncertain", "rationale": "Dry run: no independent review"}
            elif request.response_schema is None:
                out = "# Dry-run report"
            else:
                out = {}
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
