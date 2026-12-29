"""Agent harness adapters: how the service invokes and parses agent CLIs.

The pipeline is harness-agnostic everywhere except here: each harness knows
how to build the CLI invocation for a stage and how to parse the agent's
stream output into (final text, run metrics). The worker, poller, GitHub
client, state, and label state machine never touch an agent CLI directly.

Both harnesses run headless with auto-approval (qwen's `-y`, opencode's
`--auto`) so agents can edit, test, commit, push, and open PRs without
interactive approvals. The AGENT_OUTCOME marker contract lives in the
worker's prompt template and is harness-independent.
"""

from __future__ import annotations

from typing import Protocol

from .config import AgentConfig, Config, HARNESSES
from .metrics import RunMetrics, parse_opencode_output, parse_qwen_output


class Harness(Protocol):
    name: str

    def build_cmd(self, cfg: Config, agent_cfg: AgentConfig, prompt: str) -> list[str]:
        """Full argv for one stage run, prompt included."""
        ...

    def parse_output(self, output: str) -> tuple[str, RunMetrics | None]:
        """Split raw stdout into (text_to_scan_for_the_outcome_marker, metrics)."""
        ...


class QwenHarness:
    """Qwen Code CLI: `qwen -y -o stream-json -p <prompt>`."""

    name = "qwen"

    def build_cmd(self, cfg: Config, agent_cfg: AgentConfig, prompt: str) -> list[str]:
        cmd = [cfg.qwen_bin, "-y", "-o", "stream-json", "-p", prompt]
        if agent_cfg.model:
            cmd[1:1] = ["-m", agent_cfg.model]
        return cmd

    def parse_output(self, output: str) -> tuple[str, RunMetrics | None]:
        return parse_qwen_output(output)


class OpencodeHarness:
    """OpenCode CLI: `opencode run --format json --auto --standalone <prompt>`.

    `--standalone` gives each run a private server instead of the shared
    background service: the worker's timeout kill then takes the run's server
    down with it, and sessions do not accumulate in a long-lived process.
    """

    name = "opencode"

    def build_cmd(self, cfg: Config, agent_cfg: AgentConfig, prompt: str) -> list[str]:
        cmd = [cfg.opencode_bin, "run", "--format", "json", "--auto", "--standalone"]
        if agent_cfg.model:
            cmd += ["--model", agent_cfg.model]
        cmd.append(prompt)
        return cmd

    def parse_output(self, output: str) -> tuple[str, RunMetrics | None]:
        return parse_opencode_output(output)


def get_harness(cfg: Config) -> Harness:
    if cfg.harness == "opencode":
        return OpencodeHarness()
    if cfg.harness == "qwen":
        return QwenHarness()
    # load() validates this; a direct Config() construction bypasses it.
    raise ValueError(f"unknown harness: {cfg.harness!r} (expected one of {HARNESSES})")