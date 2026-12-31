"""Stage and label definitions — the single source of truth for the state machine."""

from __future__ import annotations

from dataclasses import dataclass, field

# Issue trigger labels, mapped to the stage they trigger. PR trigger labels
# live in PR_TRIGGER_TO_STAGE below: the issues endpoint returns PRs too, and
# the poller routes each item by kind in a single pass.
TRIGGER_TO_STAGE = {
    "agent:po": "po",
    "agent:architect": "architect",
    "agent:developer": "developer",
    "agent:reviewer": "reviewer",
    "agent:deploy": "deploy",
}

# PR trigger labels — Dependabot adds agent:pr_review to its PRs via
# dependabot.yml. Issue triggers keep applying to issues only and vice versa.
PR_TRIGGER_TO_STAGE = {
    "agent:pr_review": "pr_review",
}

# Every trigger label (issues + PRs). The derived maps below and label
# bootstrapping must consume the union, so PR labels get claim labels and
# busy-set membership exactly like issue labels.
ALL_TRIGGER_TO_STAGE = {**TRIGGER_TO_STAGE, **PR_TRIGGER_TO_STAGE}
STAGE_TO_TRIGGER = {v: k for k, v in ALL_TRIGGER_TO_STAGE.items()}

# Stages that receive PR numbers. Only PR stages ever do — issue and PR
# numbers share one per-repo sequence, so (repo, number) stays unique.
PR_STAGES = frozenset({"pr_review"})

# Claim labels, set by the service when a stage starts executing.
IN_PROGRESS = {stage: f"agent:{stage}_in_progress" for stage in ALL_TRIGGER_TO_STAGE.values()}

# Waiting-for-user labels; only stages with a question loop have one.
NEEDS_INFO = {
    "po": "agent:po_needs_info",
    "architect": "agent:architect_needs_info",
}

# Happy-path successor stage after 'done'.
NEXT_STAGE = {
    "po": "architect",
    "architect": "developer",
    "developer": "reviewer",
}

HUMAN_REVIEW = "agent:human_review_needed"
DEPLOY = "agent:deploy"

# Skill invoked for each stage (directory name under skills/).
SKILL_FOR_STAGE = {
    "po": "po",
    "architect": "architect",
    "developer": "developer",
    "reviewer": "reviewer",
    "deploy": "deployer",
    "pr_review": "pr-reviewer",
}

# Outcome kinds an agent may report via the AGENT_OUTCOME marker.
# 'split' is the PO's epic-split outcome: the epic leaves the pipeline and
# stays open until all its story issues are closed. 'escalated' is a
# deliberate "needs a human" verdict (e.g. the pr_review stage): the worker
# escalates immediately, without burning retries.
OUTCOME_KINDS = (
    "done", "needs_info", "failed", "approved", "changes_requested", "split", "escalated",
)

# Labels the poller treats as "something is happening / waiting on a human".
BUSY_LABELS = frozenset(IN_PROGRESS.values()) | {HUMAN_REVIEW}


@dataclass
class Outcome:
    kind: str = "unknown"  # one of OUTCOME_KINDS, or 'unknown' when unparseable
    pr: int | None = None
    detail: str = ""
    # Story issue numbers a 'split' outcome created. The service links them to
    # the epic itself rather than trusting the agent to do it.
    issues: list[int] = field(default_factory=list)