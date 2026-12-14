"""Poller: one batched sweep per interval, FIFO by issue number."""

from __future__ import annotations

import logging

from . import stages
from .github import GitHub

log = logging.getLogger(__name__)


def sweep(gh: GitHub) -> list[tuple[int, str]]:
    """Return claimable work as [(issue_number, stage)], FIFO by issue number.

    An issue is claimable when it carries exactly one trigger label and no
    busy label (in_progress / human_review_needed).
    """
    queue: list[tuple[int, str]] = []
    for issue in gh.list_open_issues():
        if "pull_request" in issue:  # the issues endpoint also returns PRs
            continue
        number = issue["number"]
        labels = {label["name"] for label in issue.get("labels", [])}

        if labels & stages.BUSY_LABELS:
            continue

        triggers = [label for label in stages.TRIGGER_TO_STAGE if label in labels]
        if not triggers:
            continue
        if len(triggers) > 1:
            log.warning(
                "issue #%s carries multiple trigger labels %s; picking %s",
                number, sorted(triggers), triggers[0],
            )
        queue.append((number, stages.TRIGGER_TO_STAGE[triggers[0]]))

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