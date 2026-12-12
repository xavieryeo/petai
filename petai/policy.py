"""Policy engine: authorised scope.

Independent of the scheduler and of models. Every external action is checked
here before a process slot is even requested; denials are journalled. Any
installed program may run; the scope limits which hosts it may name.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import re
import shutil
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class Scope(BaseModel):
    """Rules of engagement for one engagement."""

    # A misspelt key must fail: a silently ignored "exlude" would put a host in scope.
    model_config = ConfigDict(extra="forbid")

    # Hosts in scope: IPs, CIDRs or hostname globs (e.g. "*.lab.example").
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)


class Decision(BaseModel):
    allowed: bool
    reason: str = ""


_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?\b")
_HOSTISH = re.compile(r"^(?:[a-z0-9-]+\.)+[a-z]{2,}$", re.I)
_URL = re.compile(r"^[a-z][a-z0-9+.-]*://([^/:@]+@)?(\[[^\]]+\]|[^/:?#]+)", re.I)


class PolicyEngine:
    def __init__(self, scope: Scope):
        self.scope = scope

    # -- hosts ------------------------------------------------------------
    def host_in_scope(self, host: str) -> bool:
        host = host.strip().strip("[]").lower()
        if not host:
            return False
        return self._matches(host, self.scope.include) and not self._matches(host, self.scope.exclude)

    @classmethod
    def host_matches(cls, host: str, rules: list[str]) -> bool:
        """Does a host fall within a list of IP/CIDR/glob rules? Shared by scope
        checks and by secret host bindings, so both read a host the same way."""
        host = host.strip().strip("[]").lower()
        return bool(host) and cls._matches(host, rules)

    @staticmethod
    def _matches(host: str, rules: list[str]) -> bool:
        try:
            net = ipaddress.ip_network(host, strict=False)
        except ValueError:
            net = None
        for rule in rules:
            rule = rule.strip().lower()
            if net is not None:
                try:
                    rnet = ipaddress.ip_network(rule, strict=False)
                except ValueError:
                    continue
                if net.version == rnet.version and net.subnet_of(rnet):
                    return True
            elif fnmatch.fnmatch(host, rule):
                return True
        return False

    def hosts_in_argv(self, argv: list[str]) -> list[str]:
        hosts: list[str] = []
        for arg in argv[1:]:
            for part in re.split(r"[,=\s]", arg):
                if not part:
                    continue
                m = _URL.match(part)
                if m:
                    hosts.append(m.group(2))
                    continue
                hosts.extend(_IPV4.findall(part))
                if _HOSTISH.match(part) and not part.lower().endswith(
                    (".xml", ".txt", ".json", ".html", ".py", ".sh", ".log", ".csv", ".nse")
                ):
                    hosts.append(part)
        return hosts

    # -- actions ----------------------------------------------------------
    def check_exec(self, argv: list[str], *, target_address: str | None) -> Decision:
        if not argv:
            return Decision(allowed=False, reason="empty argv")
        if shutil.which(argv[0]) is None:
            return Decision(allowed=False, reason=f"tool {argv[0]!r} not installed")
        if target_address and not self.host_in_scope(target_address):
            return Decision(allowed=False, reason=f"target {target_address} out of scope")
        for host in self.hosts_in_argv(argv):
            if not self.host_in_scope(host):
                return Decision(allowed=False, reason=f"argument host {host} out of scope")
        return Decision(allowed=True)

    def describe(self) -> dict[str, Any]:
        return self.scope.model_dump()
