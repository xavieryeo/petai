import asyncio
from typing import ClassVar

import pytest

from petai.approvals import ApprovalService
from petai.artifacts import ArtifactStore
from petai.bootstrap import build_scheduler
from petai.config import Config, ProviderConfig
from petai.engagements import EngagementService
from petai.handlers import REGISTRY, Done, Fail, handler
from petai.knowledge import KnowledgeBase
from petai.models import ReasonJob
from petai.observe import explain
from petai.policy import Scope
from petai.provider_state import ProviderStateStore
from petai.providers.fake import FakeProvider
from petai.tasks import TaskRegistry
from petai.workspace import Workspace, initialize_workspace, open_workspace


@handler("test.think")
async def _think(ctx):
    if ctx.last is None:
        return ReasonJob(instruction="think")
    return Done({"text": ctx.last["text"]})


@handler("test.noop")
async def _noop(ctx):
    return Done({"ok": True})


@handler("test.fail")
async def _fail(ctx):
    return Fail("boom")


def make_case(tmp_path, responder=None, delay=0.0, slots=2, **concurrency):
    cfg = Config()
    cfg.provider = "fake"
    cfg.providers = {"fake": ProviderConfig(slots=slots, model="fake")}
    for k, v in concurrency.items():
        setattr(cfg.concurrency, k, v)
    fake = FakeProvider(responder, delay_s=delay)
    rt = WorkspaceCase(tmp_path / "ws", cfg, {"fake": fake})
    return rt, fake


def scope(**kw):
    base = dict(include=["10.0.0.0/24", "*.lab.test"], allowed_tools=["echo", "true"])
    base.update(kw)
    return Scope(**base)


def run(rt, **kw):
    return asyncio.run(rt.scheduler().run(**kw))


@pytest.fixture
def registry():
    return REGISTRY


class WorkspaceCase:
    """Test-only convenience for arranging fixtures; never passed to components."""

    instances: ClassVar[list] = []

    def __init__(self, home, config=None, providers=None):
        if not (home / "petai.db").exists():
            initialize_workspace(home, config)
        self._context = open_workspace(home)
        workspace = self._context.__enter__()
        self.workspace = Workspace(workspace.home, workspace.db, config or workspace.config)
        self.home, self.config, self.db = self.workspace.home, self.workspace.config, self.workspace.db
        self.providers = providers or {}
        self.artifacts = ArtifactStore(self.db, self.home / "artifacts")
        self.knowledge = KnowledgeBase(self.db, self.artifacts)
        self.tasks = TaskRegistry(self.db)
        self.engagements = EngagementService(self.db)
        self.approvals = ApprovalService(self.db)
        self.provider_state = ProviderStateStore(self.db)
        self._scheduler = None
        self._closed = False
        self.instances.append(self)

    def scheduler(self):
        if self._scheduler is None or self._scheduler._started:
            self._scheduler = build_scheduler(self.workspace, providers=self.providers)
        return self._scheduler

    @property
    def governor(self):
        return self.scheduler().governor

    @property
    def router(self):
        return self.scheduler().router

    def create_engagement(self, name, scope):
        return self.engagements.create_engagement(name, scope)

    def add_target(self, *args, **kw):
        return self.engagements.add_target(*args, artifacts=self.artifacts, **kw)

    def decide_approval(self, *args, **kw):
        return self.approvals.decide_approval(*args, **kw)

    def explain(self, task_id):
        return explain(self.db, task_id)

    def close(self):
        if not self._closed:
            self._context.__exit__(None, None, None)
            self._closed = True


@pytest.fixture(autouse=True)
def close_workspaces():
    yield
    for case in WorkspaceCase.instances:
        case.close()
    WorkspaceCase.instances.clear()
