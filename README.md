# agentic-coding-gh-qwen

Agentic coding orchestration using GitHub issues as the work queue and headless
Qwen Code agents as the workers.

GitHub issues drive a label-based pipeline; a polling service running on a VM
picks up labeled issues and executes each stage by invoking Qwen Code with the
skills in [`skills/`](skills/). All GitHub connectivity is outbound-only — no
public endpoints, no GitHub Actions.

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

## Deployment

The orchestration service runs on a VM (one of the user's servers), not on a
development machine. It requires a GitHub token scoped to the target repository
and a checkout of this repository for the agent skills.