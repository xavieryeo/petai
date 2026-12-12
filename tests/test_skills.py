import json

import pytest
from conftest import make_case, run, scope

from petai.cli import build_parser
from petai.config import Config, ProviderConfig
from petai.models import ReasonJob, TaskSpec
from petai.router import ModelRouter
from petai.skill_registry import SkillError, SkillRegistry


def write_skill(root, name, body, *, metadata_name=None, **overrides):
    directory = root / name
    directory.mkdir(parents=True)
    metadata = {
        "name": metadata_name or name,
        "version": "1.0.0",
        "description": f"{name} test skill",
        "triggers": ["test"],
        "required_tools": [],
        "max_context_chars": 50_000,
    }
    metadata.update(overrides)
    toml = "\n".join(
        [
            f'name = "{metadata["name"]}"',
            f'version = "{metadata["version"]}"',
            f'description = "{metadata["description"]}"',
            f"triggers = {json.dumps(metadata['triggers'])}",
            f"required_tools = {json.dumps(metadata['required_tools'])}",
            f"max_context_chars = {metadata['max_context_chars']}",
        ]
    )
    (directory / "skill.toml").write_text(toml)
    (directory / "SKILL.md").write_text(body)


def test_registry_adds_core_and_preserves_provenance(tmp_path):
    write_skill(tmp_path, "osai-core", "CORE-SENTINEL")
    write_skill(tmp_path, "rag-pipelines", "RAG-SENTINEL")
    write_skill(tmp_path, "ai-infrastructure", "INFRA-SENTINEL")
    registry = SkillRegistry(tmp_path)

    skills = registry.resolve(["rag-pipelines"])

    assert [skill.name for skill in skills] == ["osai-core", "rag-pipelines"]
    assert len(skills[0].sha256) == 64
    assert skills[0].provenance()["version"] == "1.0.0"
    rendered = SkillRegistry.render(skills)
    assert "CORE-SENTINEL" in rendered and "RAG-SENTINEL" in rendered
    assert "INFRA-SENTINEL" not in rendered


def test_registry_rejects_unknown_and_invalid_skills(tmp_path):
    write_skill(tmp_path, "osai-core", "core")
    with pytest.raises(SkillError, match="unknown skills"):
        SkillRegistry(tmp_path).resolve(["missing"])

    write_skill(tmp_path, "broken", "broken", metadata_name="different-name")
    with pytest.raises(SkillError, match="does not match directory"):
        SkillRegistry(tmp_path)


def test_registry_enforces_context_limits(tmp_path):
    write_skill(tmp_path, "osai-core", "core", max_context_chars=2)
    with pytest.raises(SkillError, match="exceeds max_context_chars"):
        SkillRegistry(tmp_path)

    other = tmp_path / "other"
    write_skill(other, "osai-core", "12345")
    write_skill(other, "web", "67890")
    with pytest.raises(SkillError, match="context limit"):
        SkillRegistry(other, max_total_chars=9).resolve(["web"])


def test_reasoning_receives_only_selected_skills(tmp_path, monkeypatch):
    skill_root = tmp_path / "skill-pack"
    write_skill(skill_root, "osai-core", "CORE-SENTINEL")
    write_skill(skill_root, "rag-pipelines", "RAG-SENTINEL")
    write_skill(skill_root, "ai-infrastructure", "INFRA-SENTINEL")
    monkeypatch.setenv("PETAI_SKILLS", str(skill_root))
    rt, fake = make_case(tmp_path / "case", responder=lambda _request: "ok")
    eid = rt.create_engagement("test", scope())
    task_id = rt.tasks.create(
        eid,
        TaskSpec(
            type="test.think",
            objective="test selected skills",
            params={"skills": ["rag-pipelines"], "model": "task-model"},
        ),
    )

    run(rt)

    assert rt.tasks.get(task_id)["state"] == "completed"
    request = fake.calls[0]
    assert request.model == "task-model"
    assert "CORE-SENTINEL" in request.prompt
    assert "RAG-SENTINEL" in request.prompt
    assert "INFRA-SENTINEL" not in request.prompt
    row = rt.db.one("SELECT context_artifact, model FROM invocations WHERE task_id = ?", (task_id,))
    context = json.loads(rt.artifacts.read_text(row["context_artifact"]))
    assert row["model"] == "task-model"
    assert [skill["name"] for skill in context["skills"]] == ["osai-core", "rag-pipelines"]
    assert all(len(skill["sha256"]) == 64 for skill in context["skills"])


def test_router_supports_task_model_and_fallback():
    config = Config(
        provider="claude",
        providers={
            "claude": ProviderConfig(model="primary", fallback="openai"),
            "openai": ProviderConfig(model="fallback"),
        },
    )
    job = ReasonJob(instruction="test", model="task-model")

    routes = ModelRouter(config, {"claude", "openai"}).candidates(job)
    assert [(route.provider, route.model) for route in routes] == [
        ("claude", "task-model"),
        ("openai", "fallback"),
    ]

    fallback_only = ModelRouter(config, {"openai"}).candidates(job)
    assert [(route.provider, route.model) for route in fallback_only] == [("openai", "fallback")]


def test_cli_accepts_skill_provider_and_model_options():
    args = build_parser().parse_args(
        [
            "task",
            "add",
            "--skills",
            "rag-pipelines,web",
            "--provider",
            "openai",
            "--model",
            "test-model",
        ]
    )
    assert args.skills == "rag-pipelines,web"
    assert args.provider == "openai"
    assert args.model == "test-model"
