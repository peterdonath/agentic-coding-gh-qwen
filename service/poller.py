"""Poller: one batched sweep per interval, FIFO by issue/PR number."""

from __future__ import annotations

import logging

from . import stages
from .github import GitHub

log = logging.getLogger(__name__)


def sweep(gh: GitHub) -> list[tuple[int, str]]:
    """Return claimable work as [(number, stage)], FIFO by number.

    An item is claimable when it carries exactly one trigger label for its
    kind and no busy label (in_progress / human_review_needed). The issues
    endpoint also returns PRs, so one pass routes both kinds: items with a
    `pull_request` key consult PR_TRIGGER_TO_STAGE, the rest
    TRIGGER_TO_STAGE — issue triggers never pick up PRs and vice versa.
    Issue and PR numbers share one per-repo sequence, so the single queue
    stays collision-free and FIFO interleaves both kinds by number order.
    """
    queue: list[tuple[int, str]] = []
    for issue in gh.list_open_issues():
        is_pr = "pull_request" in issue  # the issues endpoint also returns PRs
        trigger_map = stages.PR_TRIGGER_TO_STAGE if is_pr else stages.TRIGGER_TO_STAGE
        number = issue["number"]
        labels = {label["name"] for label in issue.get("labels", [])}

        if labels & stages.BUSY_LABELS:
            continue

        triggers = [label for label in trigger_map if label in labels]
        if not triggers:
            continue
        if len(triggers) > 1:
            log.warning(
                "issue #%s carries multiple trigger labels %s; picking %s",
                number, sorted(triggers), triggers[0],
            )
        queue.append((number, trigger_map[triggers[0]]))

    # The issue is closed at merge time (the PR's "Closes #N" fires), so the
    # deploy trigger must also be picked up from closed issues.
    for issue in gh.list_issues_by_label(stages.DEPLOY, state="all"):
        if issue.get("state") != "closed" or "pull_request" in issue:
            continue
        number = issue["number"]
        labels = {label["name"] for label in issue.get("labels", [])}
        if stages.DEPLOY not in labels or labels & stages.BUSY_LABELS:
            continue
        queue.append((number, "deploy"))

    queue.sort(key=lambda item: item[0])
    return queue