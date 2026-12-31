"""Worker PR-path tests (issue #13).

The pr_review stage runs on PR numbers: the prompt says "pull request" and
offers approved | escalated; the native issue status is skipped for PR
stages; `approved` squash-merges with no issue close and no deploy label
(v1 ends at the merge); `escalated` goes straight to human review without
burning retries — for any stage; `failed`/`unknown` keep the bounded retry
path.

Run from the repo root:  python -m unittest discover -v
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from service import stages
from service.config import Config, RepoConfig
from service.state import IssueState, State
from service.worker import Worker


class StubGitHub:
    """Records every label/PR operation, in order, for the assertions."""

    def __init__(self):
        self.events: list[tuple] = []
        self.merge_fails = False

    def add_label(self, issue, label):
        self.events.append(("add_label", issue, label))

    def remove_label(self, issue, label):
        self.events.append(("remove_label", issue, label))
        return True

    def post_comment(self, issue, body):
        self.events.append(("post_comment", issue, body))

    def set_issue_status(self, issue, status):
        self.events.append(("set_issue_status", issue, status))

    def merge_pr(self, pr):
        self.events.append(("merge_pr", pr))
        if self.merge_fails:
            raise RuntimeError("merge failed")

    def close_issue(self, issue):
        self.events.append(("close_issue", issue))

    def reopen_issue(self, issue):
        self.events.append(("reopen_issue", issue))

    def find_pr_for_issue(self, issue):
        return None

    def has(self, event: tuple) -> bool:
        return event in self.events

    def index(self, event: tuple) -> int:
        return self.events.index(event)


class TestWorkerPR(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="worker-pr-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = Config(
            repositories=[RepoConfig(repo="o/r", workspace=str(self.root))],
            runs_dir=str(self.root / "runs"),
        )
        self.state = State(str(self.root / "state.db"))
        self.addCleanup(self.state.close)
        self.repo = self.cfg.repositories[0]
        self.gh = StubGitHub()
        self.worker = Worker(self.cfg, self.gh, self.state, self.repo, self.root)

    def _stub_spawn(self, outcome_line: str):
        # No CLI launch: feed the outcome parser a synthetic final line
        # (the same override pattern test_worker_outcome.py uses).
        self.worker._spawn = lambda cmd, log_path: (outcome_line, False, 0)

    # -- prompt ---------------------------------------------------------

    def test_pr_prompt_mentions_pull_request_and_offers_verdicts(self):
        st = IssueState(repo="o/r", issue=7)
        prompt = self.worker._build_prompt(7, "pr_review", st)
        self.assertIn("pull request #7", prompt)
        self.assertIn("approved | escalated", prompt)
        self.assertIn("pr-reviewer", prompt)  # the skill name
        self.assertNotIn("Issue: #", prompt)  # no issue cross-reference

    def test_issue_prompt_unchanged(self):
        # Regression pin: the issue-pipeline prompt template is untouched.
        st = IssueState(repo="o/r", issue=3, pr_number=4)
        prompt = self.worker._build_prompt(3, "developer", st)
        self.assertIn("issue #3", prompt)
        self.assertIn("Pull request: #4", prompt)

    # -- process(): native issue status ----------------------------------

    def test_process_skips_native_status_for_pr_stages(self):
        self._stub_spawn('AGENT_OUTCOME: {"outcome": "escalated", "detail": "test"}')
        self.worker.process(7, "pr_review")
        self.assertFalse(self.gh.has(("set_issue_status", 7, "In progress")))

    def test_process_sets_native_status_for_issue_stages(self):
        # Regression pin: issue stages still move the issue to In progress.
        self._stub_spawn('AGENT_OUTCOME: {"outcome": "done"}')
        self.worker.process(3, "po")
        self.assertTrue(self.gh.has(("set_issue_status", 3, "In progress")))

    # -- transitions: pr_review -------------------------------------------

    def test_transition_approved_merges_without_close_or_deploy(self):
        st = IssueState(repo="o/r", issue=7)
        self.worker._transition(
            7, "pr_review", stages.Outcome(kind="approved"), st, False
        )
        self.assertTrue(self.gh.has(("merge_pr", 7)))
        # The claim label is dropped BEFORE the merge and never restored.
        self.assertTrue(self.gh.has(("remove_label", 7, "agent:pr_review_in_progress")))
        self.assertLess(
            self.gh.index(("remove_label", 7, "agent:pr_review_in_progress")),
            self.gh.index(("merge_pr", 7)),
        )
        self.assertFalse(any(e[0] == "close_issue" for e in self.gh.events))
        self.assertFalse(self.gh.has(("add_label", 7, stages.DEPLOY)))

    def test_transition_merge_failure_restores_claim_and_propagates(self):
        self.gh.merge_fails = True
        st = IssueState(repo="o/r", issue=7)
        with self.assertRaises(RuntimeError):
            self.worker._transition(
                7, "pr_review", stages.Outcome(kind="approved"), st, False
            )
        # The claim survives so reconciliation can re-queue the PR.
        self.assertTrue(self.gh.has(("add_label", 7, "agent:pr_review_in_progress")))

    def test_transition_escalated_goes_straight_to_human_review(self):
        st = IssueState(repo="o/r", issue=7)
        self.worker._transition(
            7,
            "pr_review",
            stages.Outcome(kind="escalated", detail="major bump needs a human"),
            st,
            False,
        )
        self.assertTrue(self.gh.has(("add_label", 7, stages.HUMAN_REVIEW)))
        self.assertEqual(st.retries, 0)  # no retry consumed
        self.assertTrue(
            any("major bump" in body for kind, _i, body in self.gh.events if kind == "post_comment")
        )

    def test_transition_failed_keeps_the_retry_path(self):
        st = IssueState(repo="o/r", issue=7)
        self.worker._transition(
            7, "pr_review", stages.Outcome(kind="failed", detail="boom"), st, False
        )
        self.assertEqual(st.retries, 1)
        self.assertTrue(self.gh.has(("add_label", 7, stages.STAGE_TO_TRIGGER["pr_review"])))
        self.assertFalse(self.gh.has(("add_label", 7, stages.HUMAN_REVIEW)))

    def test_transition_needs_info_escalates_without_question_loop(self):
        # pr_review has no NEEDS_INFO entry: the existing no-question-loop
        # path escalates instead of swapping to a label nobody watches.
        st = IssueState(repo="o/r", issue=7)
        self.worker._transition(7, "pr_review", stages.Outcome(kind="needs_info"), st, False)
        self.assertTrue(self.gh.has(("add_label", 7, stages.HUMAN_REVIEW)))

    def test_transition_off_vocabulary_outcome_escalates_without_merging(self):
        # The prompt offers approved | escalated only; anything else must
        # not merge on a guess.
        st = IssueState(repo="o/r", issue=7)
        self.worker._transition(7, "pr_review", stages.Outcome(kind="done"), st, False)
        self.assertTrue(self.gh.has(("add_label", 7, stages.HUMAN_REVIEW)))
        self.assertFalse(any(e[0] == "merge_pr" for e in self.gh.events))

    # -- transitions: escalated is a new marker for every stage ------------

    def test_transition_escalated_on_issue_stage_escalates(self):
        # Regression pin: an issue-pipeline agent emitting `escalated`
        # (previously rewritten to unknown) lands in human review instead
        # of falling through the branch chain.
        st = IssueState(repo="o/r", issue=3)
        self.worker._transition(3, "reviewer", stages.Outcome(kind="escalated"), st, False)
        self.assertTrue(self.gh.has(("add_label", 3, stages.HUMAN_REVIEW)))
        self.assertFalse(any(e[0] == "merge_pr" for e in self.gh.events))

    def test_parse_outcome_accepts_escalated(self):
        outcome = Worker._parse_outcome(
            'AGENT_OUTCOME: {"outcome": "escalated", "detail": "x"}'
        )
        self.assertEqual(outcome.kind, "escalated")
        self.assertEqual(outcome.detail, "x")


if __name__ == "__main__":
    unittest.main()
