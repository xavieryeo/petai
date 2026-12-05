import asyncio

import pytest

from petai.config import Config, ProviderConfig
from petai.handlers import REGISTRY, Done, Fail, handler
from petai.models import ReasonJob
from petai.policy import Scope
from petai.providers.fake import FakeProvider
from petai.router import ModelRouter
from petai.runtime import Runtime
from petai.scheduler import Scheduler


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


def make_rt(tmp_path, responder=None, delay=0.0, slots=2, **concurrency):
    cfg = Config()
    cfg.provider = "fake"
    cfg.providers = {"fake": ProviderConfig(slots=slots, model="fake")}
    for k, v in concurrency.items():
        setattr(cfg.concurrency, k, v)
    fake = FakeProvider(responder, delay_s=delay)
    rt = Runtime(tmp_path / "ws", cfg, {"fake": fake})
    rt.router = ModelRouter(cfg, {"fake"})
    return rt, fake


def scope(**kw):
    base = dict(include=["10.0.0.0/24", "*.lab.test"], allowed_tools=["echo", "true"])
    base.update(kw)
    return Scope(**base)


def run(rt, **kw):
    return asyncio.run(Scheduler(rt).run(**kw))


@pytest.fixture
def registry():
    return REGISTRY
