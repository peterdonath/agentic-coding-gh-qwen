# agentic-coding-gh-qwen

Agentic coding orchestration using GitHub issues as the work queue and
headless coding agents as the workers. The agent harness is pluggable:
**Qwen Code** (default) or **OpenCode**.

GitHub issues — and Dependabot PRs carrying `agent:pr_review` — drive a
label-based pipeline; a polling service picks up the labeled items and
executes each stage by invoking the agent CLI with the skills in
[`skills/`](skills/). All GitHub connectivity is outbound-only — no public
endpoints, no GitHub Actions.

## Pipeline

```
issue created → agent:po → agent:architect → agent:developer → agent:reviewer ⇄ developer
                                                                        │ approved
                                                                        ▼
                                              squash-merge + close issue → agent:deploy

PR labeled agent:pr_review (e.g. Dependabot) → pr-review agent
                                                  ├─ approved  → squash-merge
                                                  └─ escalated → agent:human_review_needed
```

- **PO** ([`skills/po`](skills/po)) — clarifies and documents business requirements.
- **Architect** ([`skills/architect`](skills/architect)) — turns requirements into a software architecture and implementation plan; may break oversized stories into subtask tracking issues.
- **Developer** ([`skills/developer`](skills/developer)) — implements the plan and opens a PR.
- **Reviewer** ([`skills/reviewer`](skills/reviewer)) — reviews the PR; loops with the developer up to a configurable round cap.
- **PR Reviewer** ([`skills/pr-reviewer`](skills/pr-reviewer)) — reviews dependency PRs (Dependabot) labeled `agent:pr_review`; runs the tests on the PR head and merges on approval (no deploy — deployment stays issue-driven).
- **Deployer** ([`skills/deployer`](skills/deployer)) — deploys after merge.

Unresolved stages and deadlocks escalate to `agent:human_review_needed`.

## Documentation

Full design — state machine, labels, claim/retry mechanics, per-stage model
and reasoning-effort configuration, dashboard roadmap — in
[`.docs/DESIGN.md`](.docs/DESIGN.md).

Each pipeline stage can run with a different model and reasoning effort
(config-driven); agents run headless with auto-approval (`qwen -y`,
`opencode run --auto`). A read-only status dashboard with streamed live agent
output is planned as a follow-up.

## How to run this project

The service runs on any host with network access to GitHub — a VM, a server,
or a container. The steps below assume a Linux environment.

### Prerequisites

- Python **3.11+**, `git`, and the `gh` CLI (authenticated with write access
  to every target repository)
- The agent CLI for your configured harness, installed and authenticated — it
  executes the agent stages:
  - `harness: qwen` (default): the `qwen` CLI
  - `harness: opencode`: the `opencode` CLI, with at least one provider
    authenticated (`opencode auth login` or provider API keys in the
    environment)
- A GitHub token (classic PAT with `repo` scope, or fine-grained with issues,
  pull requests, and **contents: write** access — merging PRs needs
  Contents: write) exported as `GH_TOKEN`; it must reach every configured
  repository

### Install

```bash
git clone https://github.com/peterdonath/agentic-coding-gh-qwen.git
cd agentic-coding-gh-qwen
uv sync            # or: python3 -m venv .venv && .venv/bin/pip install -e .
```

### Configure

```bash
cp config.example.yaml config.yaml
```

Edit `config.yaml`: list each repository under `repositories:` with either an
existing `workspace:` checkout or `clone: true` (the service clones into
`clone_root/` and keeps it updated). Adjust `harness` (`qwen` or `opencode`),
`max_review_rounds`, `max_retries`, per-stage `agents:` models, and
`deploy_command`. Model ids are harness-specific: qwen model names vs
opencode's `provider/model#variant` format. Claimed issues are moved from
"Backlog" to "In progress" via GitHub's native issue status
(`issue_status: true` by default). Then:

```bash
export GH_TOKEN=<your-token>
```

### Bootstrap labels (once per target repository)

```bash
./scripts/create_labels.sh owner/target-repo
# or, config-driven: python -m service.bootstrap_labels --config config.yaml
```

### Install the skills into the agent runtime

The agents run inside the **target** repository's checkout, so the skills in
`skills/` must be visible to the agent harness there. The `SKILL.md` format is
shared by both harnesses — the same files work for either, only the install
location differs:

- **qwen**: copy `skills/*` into the target checkout's project skills
  directory (`.qwen/skills/`) or into the service user's skills directory
  (`~/.qwen/skills/`).
- **opencode**: copy `skills/*` into the target checkout's `.opencode/skills/`
  or into the service user's `~/.config/opencode/skills/` (opencode also
  discovers `.claude/skills/` and `.agents/skills/` for compatibility).

The **pr_review** stage runs each PR in a throwaway git worktree — a fresh
checkout, see DESIGN.md — so a project-level skill install in the main
checkout is invisible there: install the skills **user-level**
(`~/.qwen/skills/`, `~/.config/opencode/skills/`) or commit them into the
target repository.

### Run

```bash
agent-service --config config.yaml --once   # single sweep, good first test
agent-service --config config.yaml          # poll-and-work loop
```

For persistence, run it under systemd (`Restart=on-failure`,
`After=network-online.target`) with `GH_TOKEN` supplied via an
`EnvironmentFile` — never in the unit file or the repo.

### Dashboard (optional)

A read-only status page showing active and recent pipeline runs, with
**live streaming of the currently running agent's output** in the browser:

```bash
# enable it in config.yaml first: dashboard: {enabled: true, host, port}
agent-dashboard --config config.yaml
```

It opens `state.db` and the `runs/` logs **read-only** — it never touches
pipeline state and needs no GitHub token. It binds to `127.0.0.1` by
default; only expose it through an authenticated reverse proxy. Run it as a
second systemd unit (`agent-dashboard.service`) alongside `agent-service`.

### Use the pipeline

1. Write an issue (epic, story, or bug report) in a watched repository.
2. Add the `agent:po` label — the PO agent picks it up within one poll
   interval. Epics are split into story issues; stories travel
   po → architect → developer → reviewer automatically.
3. Answer `agent:*_needs_info` questions by commenting and restoring the
   stage's trigger label.
4. Watch progress in the issue comments: deliverables per stage plus a
   metrics comment (model, tokens, tool calls, timing) after every run.
   Escalations land on `agent:human_review_needed`; re-label to resume.
5. Dependency PRs: have Dependabot add `agent:pr_review` to its PRs
   (`labels:` under each `updates:` entry in `dependabot.yml`). The service
   reviews each labeled PR in a throwaway per-PR git worktree — the PR's
   dependencies are installed from its lockfile and the test suite runs
   against the PR head, without touching the shared checkout — and merges
   approved ones, pinned to the head SHA the agent reviewed (a force-push
   during the review re-queues the PR to re-review the new head instead of
   merging unreviewed commits); anything it cannot approve lands on
   `agent:human_review_needed`.

   > **Security note (supply chain):** the pr_review stage installs and runs
   > code from a freshly published dependency inside an auto-approving agent
   > process that inherits `GH_TOKEN` (which can merge). Treat that as a
   > documented risk decision: keep the stage on repositories you trust,
   > read the escalations, and consider running the dependency tests
   > token-free or in a sandbox where that matters to you.