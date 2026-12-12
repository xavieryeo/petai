"""Model invocation and provenance; the caller supplies the admitted route."""

import json
import re
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from .artifacts import ArtifactStore
from .context import ContextResolver
from .db import Database
from .models import ModelRequest, ModelResponse, ProviderError, ReasonJob
from .orm import Invocation
from .policy import Scope
from .providers.registry import ProviderRegistry
from .router import Route
from .skill_registry import SkillError, SkillRegistry

WORKER_SYSTEM = """You are a reasoning worker inside PETAI, an orchestration system for an \
authorised security assessment. You do not run tools yourself: you propose actions, and the \
runtime decides whether they are permitted by the engagement scope and executes them.
Rules:
- Only make assertions supported by the evidence provided in the context.
- Cite evidence as artifact ids with 1-based line ranges taken from the numbered excerpts.
- Never cite an artifact id that does not appear in the context.
- Stay strictly within the provided scope. Do not propose actions against other hosts.
- When a response schema is provided, respond with JSON only, matching that schema.
- Otherwise follow the output format requested in the instruction."""


@dataclass
class ReasoningResult:
    invocation_id: str
    response_artifact: str | None
    response: ModelResponse | None
    error: ProviderError | None
    structured: Any = None
    problem: str | None = None


class ReasoningRunner:
    def __init__(
        self,
        db: Database,
        artifacts: ArtifactStore,
        context: ContextResolver,
        scope: Callable[[str], Scope],
        providers: ProviderRegistry,
        skills: SkillRegistry | None = None,
    ):
        self.db, self.artifacts, self.context = db, artifacts, context
        self._scope, self._providers = scope, providers
        self.skills = skills

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[None]:
        async with self._providers.session():
            yield

    async def run(self, t: dict, job: ReasonJob, route: Route) -> ReasoningResult:
        task_id = t["id"]
        eid = t["engagement_id"]
        if job.skills and self.skills is None:
            message = "reasoning skills were requested but no skill registry is configured"
            raise SkillError(message)
        selected_skills = self.skills.resolve(job.skills) if self.skills else []
        instruction = job.instruction
        if selected_skills:
            instruction += "\n\n" + SkillRegistry.render(selected_skills)
        bundle = self.context.build(t, scope=self._scope(eid).model_dump(), extra=job.extra_context)
        inv_id = self.db.next_id("INV")
        ctx_art = self.artifacts.put_json(
            {
                "system": WORKER_SYSTEM,
                "instruction": instruction,
                "skills": [skill.provenance() for skill in selected_skills],
                "context": bundle,
                "response_schema": job.response_schema,
                "provider": route.provider,
                "model": route.model,
                "effort": route.effort,
            },
            type="context",
            engagement_id=eid,
            target_id=t["target_id"],
            trust_level="runtime",
        )
        prompt = f"## Instruction\n{instruction}\n\n## Context (JSON)\n{json.dumps(bundle, indent=1, default=str)}" + (
            f"\n\n## Response schema\n{json.dumps(job.response_schema)}" if job.response_schema else ""
        )
        req = ModelRequest(
            task_id=task_id,
            model=route.model,
            system=WORKER_SYSTEM,
            prompt=prompt,
            effort=route.effort,
            response_schema=job.response_schema,
        )
        started = time.time()
        error: ProviderError | None = None
        resp = None
        try:
            resp = await self._providers[route.provider].invoke(req)
        except ProviderError as exc:
            error = exc
        latency = int((time.time() - started) * 1000)
        resp_art = None
        if resp is not None:
            resp_art = self.artifacts.put(
                resp.text,
                type="model_response",
                engagement_id=eid,
                target_id=t["target_id"],
                trust_level="model_output",
                mime_type="application/json" if job.response_schema else "text/plain",
            )
        with self.db:
            self.db.session.add(
                Invocation(
                    id=inv_id,
                    task_id=task_id,
                    engagement_id=eid,
                    provider=route.provider,
                    model=route.model,
                    status="error" if error else "ok",
                    error_kind=error.kind if error else None,
                    context_artifact=ctx_art,
                    response_artifact=resp_art,
                    session_id=resp.session_id if resp else None,
                    input_tokens=resp.input_tokens if resp else None,
                    output_tokens=resp.output_tokens if resp else None,
                    latency_ms=latency,
                    created_at=time.time(),
                )
            )
            self.artifacts.add_node(
                inv_id, "invocation", eid, {"provider": route.provider, "model": route.model, "effort": route.effort}
            )
            self.artifacts.link(task_id, inv_id, "performed")
            self.artifacts.link(inv_id, ctx_art, "consumed")
            if resp_art:
                self.artifacts.link(inv_id, resp_art, "produced")
            for ex in bundle["recent_executions"]:
                if ex.get("stdout_artifact"):
                    self.artifacts.link(ex["stdout_artifact"], inv_id, "interpreted_by")
            self.db.event(
                "invocation.finished",
                {
                    "invocation": inv_id,
                    "provider": route.provider,
                    "model": route.model,
                    "effort": route.effort,
                    "status": "error" if error else "ok",
                    "error": str(error) if error else None,
                    "latency_ms": latency,
                },
                task_id=task_id,
                engagement_id=eid,
            )

        structured, problem = (resp.structured if resp else None), None
        if resp is not None and job.response_schema:
            structured, problem = _validate(structured if structured is not None else resp.text, job.response_schema)
        return ReasoningResult(inv_id, resp_art, resp, error, structured, problem)


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def _validate(value: Any, schema: dict[str, Any]) -> tuple[Any, str | None]:
    """Light structural validation (type + required keys, recursively for objects)."""
    if isinstance(value, str):
        try:
            value = json.loads(_FENCE.sub("", value.strip()))
        except ValueError as exc:
            return None, f"response is not valid JSON ({exc})"
    problem = _check(value, schema, "$")
    return value, problem


def _check(value: Any, schema: dict[str, Any], path: str) -> str | None:
    types = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float), "boolean": bool}
    st = schema.get("type")
    if isinstance(st, str) and st in types and not isinstance(value, types[st]):
        return f"{path}: expected {st}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{path}: {value!r} not in {schema['enum']}"
    if st == "object":
        return _check_object(value, schema, path)
    if st == "array" and "items" in schema:
        for i, item in enumerate(value):
            if p := _check(item, schema["items"], f"{path}[{i}]"):
                return p
    return None


def _check_object(value: dict, schema: dict, path: str) -> str | None:
    for key in schema.get("required", []):
        if key not in value:
            return f"{path}: missing required key {key!r}"
    for key, sub in schema.get("properties", {}).items():
        if key in value and value[key] is not None and (p := _check(value[key], sub, f"{path}.{key}")):
            return p
    return None
