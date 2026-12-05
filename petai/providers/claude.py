"""Claude via the Claude Agent SDK driving the locally installed, natively
authenticated Claude Code binary. PETAI never reads Claude Code's credentials.

Built-in tools are disabled: the model proposes actions as structured output
and PETAI's own executor runs them under the policy engine.
"""

from __future__ import annotations

import asyncio
import json

import claude_agent_sdk as claude_sdk

from ..models import ModelRequest, ModelResponse, ProviderError


class ClaudeAgentProvider:
    name = "claude"
    supports_resume = True

    async def invoke(self, request: ModelRequest) -> ModelResponse:
        options = claude_sdk.ClaudeAgentOptions(
            model=request.model,
            effort=request.effort,
            thinking={"type": "adaptive"},
            # The CLI environment takes precedence over --effort; keep it in sync.
            env={"CLAUDE_CODE_EFFORT_LEVEL": request.effort},
            system_prompt=request.system,
            tools=[],  # no built-in tools: PETAI owns execution
            setting_sources=[],  # isolation: ignore filesystem settings/hooks
            max_turns=4 if request.response_schema else 1,
            resume=request.resume_session,
            output_format=(
                {"type": "json_schema", "schema": request.response_schema} if request.response_schema else None
            ),
        )
        texts: list[str] = []
        result = None
        try:
            async with asyncio.timeout(request.timeout_s):
                async for msg in claude_sdk.query(prompt=request.prompt, options=options):
                    if isinstance(msg, claude_sdk.AssistantMessage):
                        texts.extend(b.text for b in msg.content if isinstance(b, claude_sdk.TextBlock))
                    elif isinstance(msg, claude_sdk.ResultMessage):
                        result = msg
        except TimeoutError as exc:
            raise ProviderError("timeout", f"no result within {request.timeout_s}s") from exc
        except claude_sdk.CLINotFoundError as exc:
            raise ProviderError("unavailable", "Claude Code CLI not found") from exc
        except claude_sdk.ClaudeSDKError as exc:
            raise _classify(str(exc)) from exc

        if result is None:
            raise ProviderError("other", "no result message")
        if result.is_error:
            detail = " ".join(result.errors or []) or (result.result or result.subtype)
            raise _classify(detail, result.api_error_status)
        usage = result.usage or {}
        text = result.result or "\n".join(texts)
        structured = result.structured_output
        return ModelResponse(
            text=text if structured is None else json.dumps(structured),
            structured=structured,
            session_id=result.session_id,
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            raw={
                "num_turns": result.num_turns,
                "duration_ms": result.duration_ms,
                "stop_reason": result.stop_reason,
                "cost_usd": result.total_cost_usd,
            },
        )


def _classify(detail: str, status: int | None = None) -> ProviderError:
    low = detail.lower()
    if "usage limit" in low or "limit reached" in low or "quota" in low:
        return ProviderError("quota_exhausted", detail)
    if status == 429 or "rate limit" in low or "overloaded" in low or status == 529:
        return ProviderError("rate_limited", detail)
    if status in (401, 403) or "login" in low or "authenticat" in low:
        return ProviderError("auth", detail)
    if status and status >= 500:
        return ProviderError("unavailable", detail)
    return ProviderError("other", detail)
