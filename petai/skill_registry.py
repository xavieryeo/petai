"""Explicit, file-based methodology skills for reasoning jobs."""

from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass
from pathlib import Path

_FIELDS = {"name", "version", "description", "triggers", "required_tools", "max_context_chars"}


class SkillError(ValueError):
    """A skill is missing, invalid, or exceeds the configured context limit."""


def _fail(message: str) -> None:
    raise SkillError(message)


@dataclass(frozen=True)
class Skill:
    name: str
    version: str
    description: str
    triggers: tuple[str, ...]
    required_tools: tuple[str, ...]
    max_context_chars: int
    content: str
    sha256: str

    def provenance(self) -> dict[str, str]:
        return {"name": self.name, "version": self.version, "sha256": self.sha256}


class SkillRegistry:
    """Load validated skills once from ``skills/<name>/{skill.toml,SKILL.md}``."""

    def __init__(self, root: str | Path, *, max_total_chars: int = 50_000):
        self.root = Path(root)
        self.max_total_chars = max_total_chars
        self._skills = self._discover()

    def _discover(self) -> dict[str, Skill]:
        if not self.root.exists():
            return {}
        if not self.root.is_dir():
            _fail(f"skill root is not a directory: {self.root}")
        skills: dict[str, Skill] = {}
        for directory in sorted(p for p in self.root.iterdir() if p.is_dir()):
            skill = self._load(directory)
            if skill.name in skills:
                _fail(f"duplicate skill name {skill.name!r}")
            skills[skill.name] = skill
        return skills

    def _load(self, directory: Path) -> Skill:  # noqa: C901 - metadata validation is intentionally exhaustive.
        metadata_path = directory / "skill.toml"
        content_path = directory / "SKILL.md"
        if not metadata_path.is_file() or not content_path.is_file():
            _fail(f"{directory.name}: expected skill.toml and SKILL.md")
        try:
            data = tomllib.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            message = f"{directory.name}: invalid skill.toml: {exc}"
            raise SkillError(message) from exc
        unknown = set(data) - _FIELDS
        missing = _FIELDS - set(data)
        if unknown or missing:
            _fail(f"{directory.name}: unknown={sorted(unknown)}, missing={sorted(missing)}")
        if data["name"] != directory.name:
            _fail(f"{directory.name}: metadata name {data['name']!r} does not match directory")
        for field in ("name", "version", "description"):
            if not isinstance(data[field], str) or not data[field].strip():
                _fail(f"{directory.name}: {field} must be a non-empty string")
        for field in ("triggers", "required_tools"):
            if not isinstance(data[field], list) or not all(isinstance(item, str) for item in data[field]):
                _fail(f"{directory.name}: {field} must be a list of strings")
        if not isinstance(data["max_context_chars"], int) or data["max_context_chars"] <= 0:
            _fail(f"{directory.name}: max_context_chars must be a positive integer")
        content = content_path.read_text(encoding="utf-8").strip()
        if not content:
            _fail(f"{directory.name}: SKILL.md is empty")
        if len(content) > data["max_context_chars"]:
            _fail(f"{directory.name}: SKILL.md exceeds max_context_chars")
        return Skill(
            name=data["name"],
            version=data["version"],
            description=data["description"],
            triggers=tuple(data["triggers"]),
            required_tools=tuple(data["required_tools"]),
            max_context_chars=data["max_context_chars"],
            content=content,
            sha256=hashlib.sha256(content.encode()).hexdigest(),
        )

    def resolve(self, names: list[str]) -> list[Skill]:
        """Resolve explicit names, adding the shared core when available."""
        selected = list(dict.fromkeys(names))
        if selected and "osai-core" in self._skills and "osai-core" not in selected:
            selected.insert(0, "osai-core")
        unknown = [name for name in selected if name not in self._skills]
        if unknown:
            _fail(f"unknown skills: {', '.join(unknown)}")
        skills = [self._skills[name] for name in selected]
        total = sum(len(skill.content) for skill in skills)
        if total > self.max_total_chars:
            _fail(f"selected skills exceed the {self.max_total_chars}-character context limit")
        return skills

    @staticmethod
    def render(skills: list[Skill]) -> str:
        return "\n\n".join(f"## Skill: {skill.name} (v{skill.version})\n{skill.content}" for skill in skills)
