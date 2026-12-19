"""Stage and label definitions — the single source of truth for the state machine."""

from __future__ import annotations

from dataclasses import dataclass, field

# Labels that make the service pick up an issue, mapped to the stage they trigger.
TRIGGER_TO_STAGE = {
    "agent:po": "po",
    "agent:architect": "architect",
    "agent:developer": "developer",
    "agent:reviewer": "reviewer",
    "agent:deploy": "deploy",
}
STAGE_TO_TRIGGER = {v: k for k, v in TRIGGER_TO_STAGE.items()}

# Claim labels, set by the service when a stage starts executing.
IN_PROGRESS = {stage: f"agent:{stage}_in_progress" for stage in TRIGGER_TO_STAGE.values()}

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
}

# Outcome kinds an agent may report via the AGENT_OUTCOME marker.
# 'split' is the PO's epic-split outcome: the epic leaves the pipeline and
# stays open until all its story issues are closed.
OUTCOME_KINDS = ("done", "needs_info", "failed", "approved", "changes_requested", "split")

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