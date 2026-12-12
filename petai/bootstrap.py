"""Composition at application entry points. Components never receive a workspace."""

import os
from collections.abc import Mapping
from pathlib import Path

from .artifacts import ArtifactStore
from .authorization import ExecutionAuthorization
from .config import Config, ProviderConfig
from .context import ContextResolver
from .engagements import EngagementService
from .executor import Executor
from .governor import ResourceGovernor
from .handlers.runner import HandlerRunner
from .jobs import JobDispatcher
from .knowledge import KnowledgeBase
from .provider_state import ProviderStateStore
from .providers import provider_factories
from .providers.base import Provider
from .providers.registry import ProviderFactory, ProviderRegistry
from .reasoning import ReasoningRunner
from .recovery import RecoveryService
from .router import ModelRouter
from .scheduler import Scheduler
from .secrets import SecretStore
from .skill_registry import SkillRegistry
from .tasks import TaskRegistry
from .workspace import Workspace


def resolve_run_config(config: Config, *, fake: bool = False) -> Config:
    config = config.model_copy(deep=True)
    if fake:
        config.provider = "fake"
        config.providers["fake"] = ProviderConfig(model="fake")
    return config


def build_scheduler(
    workspace: Workspace,
    *,
    fake: bool = False,
    providers: Mapping[str, Provider] | None = None,
    factories: Mapping[str, ProviderFactory] | None = None,
    secrets_path: str | Path | None = None,
) -> Scheduler:
    """Build a fresh run. Supplied adapter objects remain owned by the caller.

    Factories activate only after the run lock and recovery. They are preferable
    for adapters with resources; object overrides support invocation-scoped tests.
    """
    config = resolve_run_config(workspace.config, fake=fake)
    if providers is not None and factories is not None:
        message = "supply provider objects or factories, not both"
        raise ValueError(message)
    if providers is not None:
        factories = {name: (lambda provider=provider: provider) for name, provider in providers.items()}
    if factories is None:
        names = [
            name
            for name in config.providers
            if name == config.provider or any(provider.fallback == name for provider in config.providers.values())
        ]
        factories = provider_factories(names, config.providers)
    registry = ProviderRegistry(factories, owns_adapters=providers is None)
    db = workspace.db
    artifacts = ArtifactStore(db, workspace.home / "artifacts")
    knowledge = KnowledgeBase(db, artifacts)
    tasks = TaskRegistry(db)
    engagements = EngagementService(db)
    provider_state = ProviderStateStore(db)
    secrets = SecretStore(secrets_path)
    authorization = ExecutionAuthorization(db, tasks, engagements, secrets)
    governor = ResourceGovernor(config.concurrency, config.providers, provider_state)
    skills_root = Path(os.environ.get("PETAI_SKILLS", Path(__file__).resolve().parent.parent / "skills"))
    skills = SkillRegistry(skills_root)
    jobs = JobDispatcher(
        db=db,
        tasks=tasks,
        handlers=HandlerRunner(db, tasks, artifacts, knowledge),
        reasoning=ReasoningRunner(
            db,
            artifacts,
            ContextResolver(db, artifacts, knowledge, config.context, secrets),
            engagements.scope,
            registry,
            skills,
        ),
        executor=Executor(db, artifacts, authorization, secrets),
        authorization=authorization,
        provider_state=provider_state,
    )
    return Scheduler(
        config=config.scheduler,
        workspace_path=workspace.home,
        db=db,
        tasks=tasks,
        governor=governor,
        router=ModelRouter(config, registry.names),
        jobs=jobs,
        recovery=RecoveryService(db, tasks),
    )
