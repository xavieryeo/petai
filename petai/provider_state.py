"""Persistent provider availability; no run-local admission counters."""

import time

from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert

from .db import Database
from .orm import ProviderState


class ProviderStateStore:
    def __init__(self, db: Database):
        self.db = db

    def status(self) -> list[dict]:
        with self.db.read() as s:
            return [p.to_dict() for p in s.scalars(select(ProviderState))]

    def provider_paused(self, provider: str) -> tuple[bool, str]:
        with self.db.read() as s:
            state = s.get(ProviderState, provider)
        if state and state.paused_until and state.paused_until > time.time():
            return True, state.pause_reason or ""
        return False, ""

    def paused_until(self, provider: str) -> float | None:
        """When a current pause of ``provider`` ends, or None if it is not paused."""
        with self.db.read() as s:
            state = s.get(ProviderState, provider)
        if state and state.paused_until and state.paused_until > time.time():
            return state.paused_until
        return None

    def pause_provider(self, provider: str, seconds: float, reason: str) -> None:
        until = time.time() + seconds
        with self.db:
            stmt = insert(ProviderState).values(provider=provider, paused_until=until, pause_reason=reason)
            self.db.session.execute(
                stmt.on_conflict_do_update(
                    index_elements=[ProviderState.provider],
                    set_={"paused_until": stmt.excluded.paused_until, "pause_reason": stmt.excluded.pause_reason},
                )
            )
            self.db.event("provider.paused", {"provider": provider, "until": until, "reason": reason})

    def record_failure(self, provider: str, kind: str, retry_after_s: float | None) -> None:
        """Distinguish transient throttling from exhausted allowance / auth problems."""
        if kind == "quota_exhausted":
            # Do not hammer an exhausted subscription; wait for the reset.
            self.pause_provider(provider, retry_after_s or 3600, "usage allowance exhausted")
            return
        if kind == "auth":
            self.pause_provider(provider, 10 * 365 * 86400, "authentication required (petai provider resume)")
            return
        if kind == "rate_limited":
            self.pause_provider(provider, retry_after_s or 60, "throttled")

    def resume_provider(self, provider: str) -> None:
        with self.db:
            self.db.session.execute(
                update(ProviderState)
                .where(ProviderState.provider == provider)
                .values(paused_until=None, pause_reason=None)
            )
            self.db.event("provider.resumed", {"provider": provider})
