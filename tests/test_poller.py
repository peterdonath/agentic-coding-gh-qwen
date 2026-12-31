"""Poller sweep tests: kind-aware trigger routing (issue #13).

The issues endpoint also returns PRs, so one sweep covers both kinds:
items with a `pull_request` key consult PR_TRIGGER_TO_STAGE, the rest
TRIGGER_TO_STAGE. Issue triggers never pick up PRs and vice versa; the
deploy sweep stays issue-only. Issue and PR numbers share one per-repo
sequence, so the single FIFO queue interleaves both kinds by number order.

Run from the repo root:  python -m unittest discover -v
"""

from __future__ import annotations

import unittest

from service import stages
from service.poller import sweep


class StubGitHub:
    """Minimal GitHub stub: sweep() only calls these two methods."""

    def __init__(self, open_items=None, deploy_items=None):
        self._open_items = open_items or []
        self._deploy_items = deploy_items or []
        self.deploy_sweep_calls: list[tuple[str, str]] = []

    def list_open_issues(self):
        return self._open_items

    def list_issues_by_label(self, label, state="open"):
        self.deploy_sweep_calls.append((label, state))
        return self._deploy_items


def item(number, *labels, is_pr=False, state="open"):
    entry = {"number": number, "state": state, "labels": [{"name": l} for l in labels]}
    if is_pr:
        entry["pull_request"] = {"url": f"https://api.github.com/repos/o/r/pulls/{number}"}
    return entry


class TestPollerSweep(unittest.TestCase):
    def test_pr_with_trigger_queued(self):
        gh = StubGitHub([item(5, "agent:pr_review", is_pr=True)])
        self.assertEqual(sweep(gh), [(5, "pr_review")])

    def test_pr_with_busy_label_skipped(self):
        gh = StubGitHub([
            item(5, "agent:pr_review_in_progress", is_pr=True),
            item(6, "agent:human_review_needed", is_pr=True),
        ])
        self.assertEqual(sweep(gh), [])

    def test_pr_with_only_issue_triggers_not_queued(self):
        # Kind separation: agent:po applies to issues only.
        gh = StubGitHub([item(5, "agent:po", is_pr=True)])
        self.assertEqual(sweep(gh), [])

    def test_issue_with_pr_trigger_not_queued(self):
        # Kind separation: agent:pr_review applies to PRs only.
        gh = StubGitHub([item(5, "agent:pr_review")])
        self.assertEqual(sweep(gh), [])

    def test_issue_triggers_unchanged(self):
        # Regression pin: the issue pipeline routing is untouched.
        gh = StubGitHub([
            item(1, "agent:po"),
            item(2, "agent:developer"),
            item(3),                              # no trigger
            item(4, "agent:architect_in_progress"),  # busy
        ])
        self.assertEqual(sweep(gh), [(1, "po"), (2, "developer")])

    def test_multiple_triggers_pick_first(self):
        # Regression pin: the multi-trigger warning path still picks the
        # first trigger in map order instead of queueing twice.
        gh = StubGitHub([item(1, "agent:developer", "agent:po")])
        self.assertEqual(sweep(gh), [(1, "po")])

    def test_deploy_sweep_unchanged(self):
        # Closed issues carry the deploy trigger (state="all"); the deploy
        # sweep skips PRs — deployment stays issue-driven.
        gh = StubGitHub(
            [],
            deploy_items=[
                item(9, "agent:deploy", state="closed"),
                item(10, "agent:deploy", is_pr=True, state="closed"),
                item(11, "agent:deploy", state="open"),
            ],
        )
        self.assertEqual(sweep(gh), [(9, "deploy")])
        self.assertIn((stages.DEPLOY, "all"), gh.deploy_sweep_calls)

    def test_fifo_interleaves_issues_and_prs_by_number(self):
        gh = StubGitHub([
            item(7, "agent:pr_review", is_pr=True),
            item(3, "agent:po"),
            item(5, "agent:pr_review", is_pr=True),
        ])
        self.assertEqual(sweep(gh), [(3, "po"), (5, "pr_review"), (7, "pr_review")])


if __name__ == "__main__":
    unittest.main()
