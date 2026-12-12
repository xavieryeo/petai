"""OpenAI-compatible chat completions over the Python standard library."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from ..models import ModelRequest, ModelResponse, ProviderError

_DEFAULT_BASE_URL = "https://api.openai.com/v1"
_DEFAULT_TIMEOUT_S = 120.0


class OpenAIProvider:
    name = "openai"
    supports_resume = False

    def __init__(self, config: Any):
        self.model = config.model
        self.base_url = (getattr(config, "base_url", None) or _DEFAULT_BASE_URL).rstrip("/")
        self.api_key = getattr(config, "api_key", None) or os.environ.get(
            getattr(config, "api_key_env", None) or "OPENAI_API_KEY"
        )
        self.timeout_s = getattr(config, "timeout_s", None) or _DEFAULT_TIMEOUT_S

    async def invoke(self, request: ModelRequest) -> ModelResponse:
        return await asyncio.to_thread(self._invoke, request)

    def _invoke(self, request: ModelRequest) -> ModelResponse:
        body: dict[str, Any] = {
            "model": request.model or self.model,
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.prompt},
            ],
        }
        if request.response_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "response",
                    "schema": request.response_schema,
                    "strict": True,
                },
            }

        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        url = f"{self.base_url}/chat/completions"
        if urllib.parse.urlsplit(url).scheme not in {"http", "https"}:
            raise ProviderError("other", "base_url must use HTTP or HTTPS")
        http_request = urllib.request.Request(  # noqa: S310 - only HTTP(S) URLs reach the transport.
            url,
            data=json.dumps(body).encode(),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(http_request, timeout=self.timeout_s) as response:  # noqa: S310
                response_body = response.read()
        except urllib.error.HTTPError as exc:
            raise _http_error(exc) from exc
        except TimeoutError as exc:
            raise ProviderError("timeout", str(exc) or "request timed out") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise ProviderError("timeout", str(exc.reason)) from exc
            raise ProviderError("unavailable", str(exc.reason)) from exc
        except OSError as exc:
            raise ProviderError("unavailable", str(exc)) from exc

        try:
            payload = json.loads(response_body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ProviderError("malformed", "response was not valid JSON") from exc
        return _parse_response(payload, structured=request.response_schema is not None)


def _parse_response(payload: Any, *, structured: bool) -> ModelResponse:
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError("malformed", "response did not contain message content") from exc
    if not isinstance(content, str):
        raise ProviderError("malformed", "response message content was not a string")

    parsed = None
    if structured:
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ProviderError("malformed", "structured response was not valid JSON") from exc

    usage = payload.get("usage") or {}
    if not isinstance(usage, dict):
        raise ProviderError("malformed", "response usage was not an object")
    return ModelResponse(
        text=content,
        structured=parsed,
        session_id=payload.get("id"),
        input_tokens=usage.get("prompt_tokens"),
        output_tokens=usage.get("completion_tokens"),
        raw=payload,
    )


def _http_error(exc: urllib.error.HTTPError) -> ProviderError:
    try:
        detail = exc.read().decode(errors="replace")
        error = json.loads(detail)
        if isinstance(error, dict) and isinstance(error.get("error"), dict):
            detail = str(error["error"].get("message") or detail)
    except OSError, json.JSONDecodeError:
        detail = str(exc)

    if exc.code in (401, 403):
        kind = "auth"
    elif exc.code == 429:
        kind = "rate_limited"
    elif exc.code in (408, 504):
        kind = "timeout"
    elif exc.code >= 500:
        kind = "unavailable"
    else:
        kind = "other"

    retry_after_s = None
    if kind == "rate_limited":
        retry_after = exc.headers.get("Retry-After")
        if retry_after:
            with contextlib.suppress(ValueError):
                retry_after_s = max(0.0, float(retry_after))
    return ProviderError(kind, detail, retry_after_s=retry_after_s)
