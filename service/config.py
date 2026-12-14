"""Configuration loading and validation (see config.example.yaml)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

STAGES = ("po", "architect", "developer", "reviewer", "deploy")


@dataclass
class AgentConfig:
    model: str | None = None
    reasoning_effort: str | None = None


@dataclass
class Config:
    repo: str = ""
    workspace: str = ""
    poll_interval_seconds: int = 60
    max_retries: int = 2
    max_review_rounds: int = 3
    agent_timeout_seconds: int = 3600
    deploy_command: str = ""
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


def load(path: str | Path) -> Config:
    raw = yaml.safe_load(Path(path).read_text()) or {}

    unknown_top = set(raw) - set(Config.__dataclass_fields__)
    if unknown_top:
        raise ValueError(f"config: unknown keys: {sorted(unknown_top)}")
    if "/" not in raw.get("repo", ""):
        raise ValueError("config: 'repo' is required as 'owner/name'")
    if not raw.get("workspace"):
        raise ValueError("config: 'workspace' is required")

    agents_raw = raw.pop("agents", None) or {}
    unknown_stages = set(agents_raw) - set(STAGES) - {"default"}
    if unknown_stages:
        raise ValueError(f"config: unknown agent stages: {sorted(unknown_stages)}")
    agents: dict[str, AgentConfig] = {}
    for name, spec in agents_raw.items():
        spec = spec or {}
        unknown = set(spec) - {"model", "reasoning_effort"}
        if unknown:
            raise ValueError(f"config: agents.{name}: unknown keys: {sorted(unknown)}")
        agents[name] = AgentConfig(**spec)

    cfg = Config(**raw, agents=agents)
    if cfg.max_review_rounds < 1:
        raise ValueError("config: max_review_rounds must be >= 1")
    if cfg.poll_interval_seconds < 10:
        raise ValueError("config: poll_interval_seconds must be >= 10")
    return cfg