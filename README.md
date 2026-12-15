# agentic-coding-gh-qwen

Agentic coding orchestration using GitHub issues as the work queue and headless
Qwen Code agents as the workers.

GitHub issues drive a label-based pipeline; a polling service picks up labeled
issues and executes each stage by invoking Qwen Code with the skills in
[`skills/`](skills/). All GitHub connectivity is outbound-only — no public
endpoints, no GitHub Actions.

## Pipeline

```
issue created → agent:po → agent:architect → agent:developer → agent:reviewer ⇄ developer
                                                                        │ approved
                                                                        ▼
                                              squash-merge + close issue → agent:deploy
```

- **PO** ([`skills/po`](skills/po)) — clarifies and documents business requirements.
- **Architect** ([`skills/architect`](skills/architect)) — turns requirements into a software architecture and implementation plan; may break oversized stories into subtask tracking issues.
- **Developer** ([`skills/developer`](skills/developer)) — implements the plan and opens a PR.
- **Reviewer** ([`skills/reviewer`](skills/reviewer)) — reviews the PR; loops with the developer up to a configurable round cap.
- **Deployer** ([`skills/deployer`](skills/deployer)) — deploys after merge.

Unresolved stages and deadlocks escalate to `agent:human_review_needed`.

## Documentation

Full design — state machine, labels, claim/retry mechanics, per-stage model
and reasoning-effort configuration, dashboard roadmap — in
[`.docs/DESIGN.md`](.docs/DESIGN.md).

Each pipeline stage can run with a different model and reasoning effort
(config-driven); agents run headless in `-y` (yolo) mode. A read-only status
dashboard with streamed live agent output is planned as a follow-up.

## How to run this project

The service runs on any host with network access to GitHub — a VM, a server,
or a container. The steps below assume a Linux environment.

### Prerequisites

- Python **3.11+**, `git`, and the `gh` CLI (authenticated with write access
  to every target repository)
- The `qwen` CLI installed and authenticated — it executes the agent stages
- A GitHub token (classic PAT with `repo` scope, or fine-grained with issues/PR
  access) exported as `GH_TOKEN`; it must reach every configured repository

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
`clone_root/` and keeps it updated). Adjust `max_review_rounds`,
`max_retries`, per-stage `agents:` models, and `deploy_command`. Claimed
issues are moved from "Backlog" to "In progress" via GitHub's native issue
status (`issue_status: true` by default). Then:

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
`skills/` must be visible to qwen there — copy `skills/*` into the target
checkout's project skills directory (`.qwen/skills/`) or into the service
user's skills directory (`~/.qwen/skills/`).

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