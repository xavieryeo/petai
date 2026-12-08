"""Own adapter activation and cleanup for one run, independently of routing."""

from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager

from .base import Provider

ProviderFactory = Callable[[], Provider]


class ProviderRegistry:
    def __init__(self, factories: Mapping[str, ProviderFactory], *, owns_adapters: bool = True):
        self._factories = dict(factories)
        self._owns_adapters = owns_adapters
        self._providers: dict[str, Provider] = {}

    @property
    def names(self) -> set[str]:
        return set(self._factories)

    def __getitem__(self, name: str) -> Provider:
        return self._providers[name]

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[None]:
        async with AsyncExitStack() as stack:
            registered: set[int] = set()
            try:
                for name, factory in self._factories.items():
                    provider = factory()
                    # Existing adapters are invocation-scoped. Adapters with session
                    # resources can expose aclose; register it immediately on creation.
                    close = getattr(provider, "aclose", None)
                    if self._owns_adapters and close is not None and id(provider) not in registered:
                        stack.push_async_callback(close)
                        registered.add(id(provider))
                    self._providers[name] = provider
                yield
            finally:
                self._providers.clear()
