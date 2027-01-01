"""Reconcile tests: stale PR claims re-queue like issue claims (issue #13).

reconcile() used to skip items with a `pull_request` key, so a crashed PR
run left its claim label forever. PR claims now re-queue to the stage's
trigger label exactly like issue claims, and the stale-claim cap still
escalates to human review after MAX_STALE_CLAIMS passes.

Run from the repo root:  python -m unittest discover -v
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from service import stages
from service.config import RepoConfig
from service.main import MAX_STALE_CLAIMS, reconcile
from service.state import State


class StubGitHub:
    """Serves canned items per label and records the worker-side ops."""

    def __init__(self, items_by_label: dict[str, list[dict]]):
        self._items = items_by_label
        self.added: list[tuple[int, str]] = []
        self.removed: list[tuple[int, str]] = []
        self.comments: list[tuple[int, str]] = []

    def list_issues_by_label(self, label, state="open"):
        return list(self._items.get(label, []))

    def add_label(self, issue, label):
        self.added.append((issue, label))

    def remove_label(self, issue, label):
        self.removed.append((issue, label))
        return True

    def post_comment(self, issue, body):
        self.comments.append((issue, body))


def pr(number):
    return {"number": number, "pull_request": {"url": f"https://api.github.com/pulls/{number}"}}


class TestReconcilePR(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="reconcile-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = State(str(self.root / "state.db"))
        self.addCleanup(self.state.close)
        self.repo_cfg = RepoConfig(repo="o/r", workspace=str(self.root))

    def test_stale_pr_claim_requeues(self):
        gh = StubGitHub({"agent:pr_review_in_progress": [pr(7)]})
        reconcile(gh, self.state, self.repo_cfg)
        self.assertIn((7, "agent:pr_review"), gh.added)  # re-queued to the PR trigger
        self.assertIn((7, "agent:pr_review_in_progress"), gh.removed)
        self.assertEqual(self.state.issue_state("o/r", 7).stale_claims, 1)

    def test_repeated_stale_pr_claims_still_escalate(self):
        gh = StubGitHub({"agent:pr_review_in_progress": [pr(7)]})
        for _ in range(MAX_STALE_CLAIMS):
            reconcile(gh, self.state, self.repo_cfg)
        self.assertEqual(self.state.issue_state("o/r", 7).stale_claims, MAX_STALE_CLAIMS)
        # One more stale pass crosses the cap: escalate instead of re-queue.
        reconcile(gh, self.state, self.repo_cfg)
        self.assertEqual(self.state.issue_state("o/r", 7).stale_claims, MAX_STALE_CLAIMS + 1)
        self.assertIn((7, stages.HUMAN_REVIEW), gh.added)
        self.assertTrue(any("human review" in body for _, body in gh.comments))

    def test_stale_issue_claim_requeues(self):
        # Regression pin: the issue pipeline reconciliation is untouched.
        gh = StubGitHub({"agent:po_in_progress": [{"number": 3}]})
        reconcile(gh, self.state, self.repo_cfg)
        self.assertIn((3, "agent:po"), gh.added)
        self.assertIn((3, "agent:po_in_progress"), gh.removed)
        self.assertEqual(self.state.issue_state("o/r", 3).stale_claims, 1)

    def test_clean_items_untouched(self):
        # No stale claims anywhere: no label churn, no state rows created.
        gh = StubGitHub({})
        reconcile(gh, self.state, self.repo_cfg)
        self.assertEqual(gh.added, [])
        self.assertEqual(gh.removed, [])
        self.assertEqual(gh.comments, [])


if __name__ == "__main__":
    unittest.main()
