"""Policy engine: authorised scope and human approval gates.

Independent of the scheduler and of models. Every external action is checked
here before a process slot is even requested; denials are journalled.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import re
import shutil
from typing import Any

from pydantic import BaseModel, Field


class Scope(BaseModel):
    """Rules of engagement for one engagement."""

    # Hosts in scope: IPs, CIDRs or hostname globs (e.g. "*.lab.example").
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    # Binaries the executor may run (basename).
    allowed_tools: list[str] = Field(default_factory=list)
    # Binaries that need explicit human approval per invocation.
    approval_required: list[str] = Field(default_factory=list)
    # Argument substrings that are always refused (e.g. destructive flags).
    denied_args: list[str] = Field(default_factory=list)
    # Optional authorised window (unix timestamps).
    not_before: float | None = None
    not_after: float | None = None


class Decision(BaseModel):
    allowed: bool
    needs_approval: bool = False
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
    def check_exec(self, argv: list[str], *, target_address: str | None, now: float) -> Decision:
        s = self.scope
        if not argv:
            return Decision(allowed=False, reason="empty argv")
        if s.not_before and now < s.not_before or s.not_after and now > s.not_after:
            return Decision(allowed=False, reason="outside authorised time window")
        tool = argv[0].rsplit("/", 1)[-1]
        if tool not in s.allowed_tools:
            return Decision(allowed=False, reason=f"tool {tool!r} not in allowed_tools")
        if shutil.which(argv[0]) is None:
            return Decision(allowed=False, reason=f"tool {argv[0]!r} not installed")
        joined = " ".join(argv)
        for bad in s.denied_args:
            if bad in joined:
                return Decision(allowed=False, reason=f"denied argument {bad!r}")
        if target_address and not self.host_in_scope(target_address):
            return Decision(allowed=False, reason=f"target {target_address} out of scope")
        for host in self.hosts_in_argv(argv):
            if not self.host_in_scope(host):
                return Decision(allowed=False, reason=f"argument host {host} out of scope")
        if tool in s.approval_required:
            return Decision(allowed=True, needs_approval=True, reason=f"{tool} requires approval")
        return Decision(allowed=True)

    def describe(self) -> dict[str, Any]:
        return self.scope.model_dump()
