"""Persistent provider availability; no run-local admission counters."""

import time

from .db import Database


class ProviderStateStore:
    def __init__(self, db: Database):
        self.db = db

    def status(self) -> list[dict]:
        return [dict(row) for row in self.db.all("SELECT * FROM provider_state")]

    def provider_paused(self, provider: str) -> tuple[bool, str]:
        row = self.db.one("SELECT paused_until, pause_reason FROM provider_state WHERE provider=?", (provider,))
        if row and row["paused_until"] and row["paused_until"] > time.time():
            return True, row["pause_reason"] or ""
        return False, ""

    def pause_provider(self, provider: str, seconds: float, reason: str) -> None:
        until = time.time() + seconds
        with self.db:
            self.db.execute(
                "INSERT INTO provider_state(provider, paused_until, pause_reason) VALUES (?,?,?) "
                "ON CONFLICT(provider) DO UPDATE SET paused_until=excluded.paused_until,"
                " pause_reason=excluded.pause_reason",
                (provider, until, reason),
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
            self.db.execute(
                "UPDATE provider_state SET paused_until=NULL, pause_reason=NULL WHERE provider=?",
                (provider,),
            )
            self.db.event("provider.resumed", {"provider": provider})
