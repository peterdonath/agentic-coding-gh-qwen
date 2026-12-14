"""Configuration loading and validation (see config.example.yaml)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .projects import ProjectConfig

STAGES = ("po", "architect", "developer", "reviewer", "deploy")


@dataclass
class AgentConfig:
    model: str | None = None
    reasoning_effort: str | None = None


@dataclass
class RepoConfig:
    repo: str                       # owner/name
    workspace: str | None = None    # existing checkout path (when clone is false)
    clone: bool = False             # service clones into clone_root/<owner>__<repo>
    url: str | None = None          # clone URL; defaults to https://github.com/<repo>.git
    deploy_command: str = ""

    @property
    def slug(self) -> str:
        return self.repo.replace("/", "__")

    @property
    def clone_url(self) -> str:
        return self.url or f"https://github.com/{self.repo}.git"


@dataclass
class Config:
    repositories: list[RepoConfig] = field(default_factory=list)
    project: ProjectConfig | None = None
    clone_root: str = "workspaces"
    poll_interval_seconds: int = 60
    max_retries: int = 2
    max_review_rounds: int = 3
    agent_timeout_seconds: int = 3600
    qwen_bin: str = "qwen"
    state_db: str = "state.db"
    runs_dir: str = "runs"
    token_env: str = "GH_TOKEN"
    agents: dict[str, AgentConfig] = field(default_factory=dict)

    def agent_config(self, stage: str) -> AgentConfig:
        """Resolve per-stage settings over the `default` entry."""
        default = self.agents.get("default", AgentConfig())
        override = self.agents.get(stage, AgentConfig())
        return AgentConfig(
            model=override.model or default.model,
            reasoning_effort=override.reasoning_effort or default.reasoning_effort,
        )

    @property
    def token(self) -> str:
        token = os.environ.get(self.token_env, "")
        if not token:
            raise SystemExit(f"environment variable {self.token_env} is not set")
        return token


def _parse_agents(raw: dict) -> dict[str, AgentConfig]:
    unknown_stages = set(raw) - set(STAGES) - {"default"}
    if unknown_stages:
        raise ValueError(f"config: unknown agent stages: {sorted(unknown_stages)}")
    agents: dict[str, AgentConfig] = {}
    for name, spec in raw.items():
        spec = spec or {}
        unknown = set(spec) - {"model", "reasoning_effort"}
        if unknown:
            raise ValueError(f"config: agents.{name}: unknown keys: {sorted(unknown)}")
        agents[name] = AgentConfig(**spec)
    return agents


def _parse_project(raw: object) -> ProjectConfig:
    if not isinstance(raw, dict):
        raise ValueError("config: 'project' must be a mapping")
    unknown = set(raw) - {"owner", "number", "status_field", "in_progress"}
    if unknown:
        raise ValueError(f"config: project: unknown keys: {sorted(unknown)}")
    if not raw.get("owner"):
        raise ValueError("config: project.owner is required")
    number = raw.get("number")
    if not isinstance(number, int):
        raise ValueError("config: project.number is required (integer project number)")
    return ProjectConfig(
        owner=raw["owner"],
        number=number,
        status_field=raw.get("status_field", "Status"),
        in_progress=raw.get("in_progress", "In progress"),
    )


def _parse_repo(raw: object) -> RepoConfig:
    if not isinstance(raw, dict):
        raise ValueError("config: each repository entry must be a mapping")
    unknown = set(raw) - {"repo", "workspace", "clone", "url", "deploy_command"}
    if unknown:
        raise ValueError(f"config: repository entry: unknown keys: {sorted(unknown)}")
    repo = raw.get("repo", "")
    if "/" not in repo:
        raise ValueError(f"config: repository 'repo' is required as 'owner/name' (got {repo!r})")
    if raw.get("clone") and raw.get("workspace"):
        raise ValueError(f"config: repositories[{repo}]: set either 'workspace' or 'clone', not both")
    if not raw.get("clone") and not raw.get("workspace"):
        raise ValueError(f"config: repositories[{repo}]: set 'workspace' or 'clone: true'")
    return RepoConfig(**raw)


def load(path: str | Path) -> Config:
    raw = yaml.safe_load(Path(path).read_text()) or {}
    if not isinstance(raw, dict):
        raise ValueError("config: top level must be a mapping")

    agents_raw = raw.pop("agents", None) or {}
    repos_raw = raw.pop("repositories", None)
    project_raw = raw.pop("project", None)

    # Deprecated single-repo form: repo/workspace/deploy_command at top level.
    legacy = {key: raw.pop(key) for key in ("repo", "workspace", "deploy_command") if key in raw}

    if repos_raw is not None:
        if legacy.get("repo"):
            raise ValueError("config: use either 'repositories' or the legacy 'repo' key, not both")
        if not isinstance(repos_raw, list) or not repos_raw:
            raise ValueError("config: 'repositories' must be a non-empty list")
        repositories = [_parse_repo(entry) for entry in repos_raw]
    elif legacy.get("repo"):
        repositories = [
            RepoConfig(
                repo=legacy["repo"],
                workspace=legacy.get("workspace"),
                deploy_command=legacy.get("deploy_command", ""),
            )
        ]
    else:
        raise ValueError("config: 'repositories' is required (see config.example.yaml)")

    unknown_top = set(raw) - set(Config.__dataclass_fields__)
    if unknown_top:
        raise ValueError(f"config: unknown keys: {sorted(unknown_top)}")

    seen: set[str] = set()
    for rc in repositories:
        if rc.repo in seen:
            raise ValueError(f"config: duplicate repository entry: {rc.repo}")
        seen.add(rc.repo)

    cfg = Config(
        repositories=repositories,
        agents=_parse_agents(agents_raw),
        project=_parse_project(project_raw) if project_raw is not None else None,
        **raw,
    )
    if cfg.max_review_rounds < 1:
        raise ValueError("config: max_review_rounds must be >= 1")
    if cfg.poll_interval_seconds < 10:
        raise ValueError("config: poll_interval_seconds must be >= 10")
    return cfg