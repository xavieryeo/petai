"""Engagement secrets.

Credentials live in a file that stays yours, like the scope file. Their values
are never copied into the database, the journal, artifacts or the model's
context: a value is read from the file and spliced into a command's argv only at
the moment the process is spawned, and redacted back out of the command's
output. The model sees a secret's name, its host binding and a hint -- never its
value -- and refers to it with a ``${secret:NAME}`` placeholder.

The file is re-read on every access, so a credential discovered mid-engagement
is usable as soon as it is added to the file; no restart, no reload command.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .policy import Decision, PolicyEngine

_PLACEHOLDER = re.compile(r"\$\{secret:([A-Za-z0-9_]+)\}")


class SecretsError(ValueError):
    """The secrets file exists but could not be read or parsed.

    Raised for a malformed file -- including a half-written one caught during a
    live edit -- and for a referenced name the file does not define. Callers that
    gate execution turn it into a denial; a resolution caught here never spawns.
    """


@dataclass(frozen=True)
class Secret:
    name: str
    value: str
    hosts: tuple[str, ...]  # empty => usable on any in-scope host
    hint: str = ""


def _parse(name: str, entry: object) -> Secret:
    if isinstance(entry, str):
        return Secret(name, entry, ())
    if isinstance(entry, dict):
        value = entry.get("value")
        if not isinstance(value, str):
            message = f"secret {name!r}: 'value' is required and must be a string"
            raise SecretsError(message)
        hosts = entry.get("hosts", [])
        if not isinstance(hosts, list) or not all(isinstance(h, str) for h in hosts):
            message = f"secret {name!r}: 'hosts' must be a list of strings"
            raise SecretsError(message)
        unknown = set(entry) - {"value", "hosts", "hint"}
        if unknown:
            # A misspelt "host" must fail rather than silently widen where a
            # credential may be sent, the way a misspelt scope key does.
            message = f"secret {name!r}: unknown keys {', '.join(sorted(unknown))}"
            raise SecretsError(message)
        return Secret(name, value, tuple(hosts), str(entry.get("hint", "")))
    message = f"secret {name!r} must be a string or a table"
    raise SecretsError(message)


class SecretStore:
    """Reads the secrets file live on every access."""

    def __init__(self, path: str | Path | None):
        self._path = Path(path) if path else None

    def _load(self) -> dict[str, Secret]:
        if self._path is None or not self._path.exists():
            return {}
        try:
            raw = tomllib.loads(self._path.read_text())
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise SecretsError(str(exc)) from exc
        return {name: _parse(name, entry) for name, entry in raw.items()}

    @staticmethod
    def referenced(argv: list[str]) -> list[str]:
        """Secret names referenced by ``${secret:NAME}`` placeholders in argv."""
        names: list[str] = []
        for arg in argv:
            for match in _PLACEHOLDER.finditer(arg):
                if match.group(1) not in names:
                    names.append(match.group(1))
        return names

    def check(self, argv: list[str], policy: PolicyEngine) -> Decision:
        """Validate the secret references in argv: each name must exist, and a
        host-bound secret may appear only in a command whose every named host
        falls within its binding. Checked at authorize time, so a bad reference
        denies and journals like any other policy failure -- the name only."""
        names = self.referenced(argv)
        if not names:
            return Decision(allowed=True)
        try:
            entries = self._load()
        except SecretsError as exc:
            return Decision(allowed=False, reason=f"secrets file unreadable: {exc}")
        command_hosts = policy.hosts_in_argv(argv)
        for name in names:
            secret = entries.get(name)
            if secret is None:
                return Decision(allowed=False, reason=f"secret {name!r} not in secrets file")
            if secret.hosts:
                if not command_hosts:
                    return Decision(
                        allowed=False,
                        reason=f"secret {name!r} is host-bound but the command names no host",
                    )
                for host in command_hosts:
                    if not PolicyEngine.host_matches(host, list(secret.hosts)):
                        return Decision(
                            allowed=False, reason=f"secret {name!r} is not permitted for host {host}"
                        )
        return Decision(allowed=True)

    def resolve(self, argv: list[str]) -> tuple[list[str], list[tuple[str, str]]]:
        """Return argv with placeholders replaced by their values, and the
        ``(name, value)`` pairs used so the caller can redact them from output.
        Raises SecretsError if a referenced name is missing; the authorize-time
        check should have caught that, so this only fires on a mid-flight edit."""
        entries = self._load()
        used: dict[str, str] = {}

        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            secret = entries.get(name)
            if secret is None:
                message = f"secret {name!r} not in secrets file"
                raise SecretsError(message)
            used[name] = secret.value
            return secret.value

        resolved = [_PLACEHOLDER.sub(replace, arg) for arg in argv]
        return resolved, list(used.items())

    @staticmethod
    def redact(data: bytes, used: list[tuple[str, str]]) -> bytes:
        """Replace each resolved value with ``«name»`` before output is stored."""
        for name, value in used:
            if value:
                data = data.replace(value.encode(), f"«{name}»".encode())
        return data

    def listing(self) -> list[dict[str, object]]:
        """Names, host bindings and hints -- never values. Raises on a bad file."""
        return [
            {"name": s.name, "hosts": list(s.hosts), "hint": s.hint} for s in self._load().values()
        ]

    def context_entries(self) -> list[dict[str, object]]:
        """What the model is shown. Swallows a bad file (it is not the model's
        problem to report); an unreadable file simply offers no secrets."""
        try:
            entries = self._load()
        except SecretsError:
            return []
        return [
            {
                "name": s.name,
                "hosts": list(s.hosts) or ["any in-scope host"],
                "hint": s.hint,
                "placeholder": f"${{secret:{s.name}}}",
            }
            for s in entries.values()
        ]
