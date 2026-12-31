"""Worker PR-path tests (issue #13).

The pr_review stage runs on PR numbers: the prompt says "pull request" and
offers approved | escalated | failed; the native issue status is skipped for
PR stages; `approved` squash-merges — pinned to the head SHA read before the
agent launched, so a force-push during the run cannot merge unreviewed
commits (a moved head re-queues for re-review, bounded: the retry counter
accumulates across cycles and only a successful merge resets it; any other
merge failure escalates instead of leaving the PR stuck behind a busy label);
`escalated` goes straight to human review without burning retries — for any
stage; `failed`/`unknown` keep the bounded retry path; PR runs happen in a
throwaway detached worktree at the PR head, removed after the run even when
it raises, so neither branch state nor installed dependencies leak into the
shared workspace.

Run from the repo root:  python -m unittest discover -v
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from service import stages
from service.config import Config, RepoConfig
from service.github import RateLimitExceeded
from service.state import IssueState, State
from service.worker import Worker
from service.workspace import make_pr_worktree, remove_pr_worktree


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(("git", *args), cwd=cwd, check=True, capture_output=True, text=True)
    return proc.stdout.strip()


_IDENT = ("-c", "user.name=t", "-c", "user.email=t@e")


def _init_git_repo(root: Path) -> tuple[Path, str, str]:
    """Bare origin + workspace clone + a PR head ref, for the worktree tests.

    Mirrors GitHub: the "PR" is a branch published as `refs/pull/7/head`
    (SINGULAR — the git ref GitHub publishes; /pulls/ is the REST API path
    and is not a git ref). That is the ref make_pr_worktree fetches.
    Returns (workspace, default_branch, pr_head_sha).
    """
    remote = root / "remote.git"
    _git(["init", "-q", "--bare", str(remote)], root)
    ws = root / "ws"
    ws.mkdir()
    _git(["init", "-q"], ws)
    _git([*_IDENT, "commit", "-q", "--allow-empty", "-m", "init"], ws)
    _git(["remote", "add", "origin", str(remote)], ws)
    _git(["push", "-q", "origin", "HEAD"], ws)
    default_branch = _git(["symbolic-ref", "--short", "HEAD"], ws)
    _git(["checkout", "-q", "-b", "dependabot/bump"], ws)
    _git([*_IDENT, "commit", "-q", "--allow-empty", "-m", "bump"], ws)
    head_sha = _git(["rev-parse", "HEAD"], ws)
    _git(["push", "-q", "origin", "HEAD:refs/pull/7/head"], ws)
    _git(["checkout", "-q", default_branch], ws)
    return ws, default_branch, head_sha


class StubGitHub:
    """Records every label/PR operation, in order, for the assertions."""

    def __init__(self):
        self.events: list[tuple] = []
        self.merge_fails = False
        self.merge_error: Exception | None = None  # raised instead of RuntimeError
        self.head_sha = "sha000"
        self.head_fetch_error: Exception | None = None

    def add_label(self, issue, label):
        self.events.append(("add_label", issue, label))

    def remove_label(self, issue, label):
        self.events.append(("remove_label", issue, label))
        return True

    def post_comment(self, issue, body):
        self.events.append(("post_comment", issue, body))

    def set_issue_status(self, issue, status):
        self.events.append(("set_issue_status", issue, status))

    def get_pr(self, pr):
        if self.head_fetch_error:
            raise self.head_fetch_error
        return {"head": {"sha": self.head_sha}}

    def merge_pr(self, pr, sha=None):
        self.events.append(("merge_pr", pr, sha))
        if self.merge_error:
            raise self.merge_error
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
        # A real git repo (with origin + a PR head ref): process() creates
        # the review worktree from it.
        self.ws, self.default_branch, self.head_sha = _init_git_repo(self.root)
        self.cfg = Config(
            repositories=[RepoConfig(repo="o/r", workspace=str(self.ws))],
            runs_dir=str(self.root / "runs"),
        )
        self.state = State(str(self.root / "state.db"))
        self.addCleanup(self.state.close)
        self.repo = self.cfg.repositories[0]
        self.gh = StubGitHub()
        self.worker = Worker(self.cfg, self.gh, self.state, self.repo, self.ws)

    def _stub_spawn(self, outcome_line: str):
        # No CLI launch: feed the outcome parser a synthetic final line
        # (the same override pattern test_worker_outcome.py uses). The calls
        # are recorded so tests can assert the agent never launched.
        self.spawn_calls: list = []
        calls = self.spawn_calls

        def fake(cmd, log_path, cwd=None):
            calls.append((cmd, cwd))
            return (outcome_line, False, 0)

        self.worker._spawn = fake

    # -- prompt ---------------------------------------------------------

    def test_pr_prompt_mentions_pull_request_and_offers_verdicts(self):
        st = IssueState(repo="o/r", issue=7)
        prompt = self.worker._build_prompt(7, "pr_review", st)
        self.assertIn("pull request #7", prompt)
        self.assertIn("approved | escalated | failed", prompt)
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
        # No reviewed SHA threaded in: the merge is unpinned (sha=None).
        self.assertTrue(self.gh.has(("merge_pr", 7, None)))
        # The claim label is dropped BEFORE the merge and never restored.
        self.assertTrue(self.gh.has(("remove_label", 7, "agent:pr_review_in_progress")))
        self.assertLess(
            self.gh.index(("remove_label", 7, "agent:pr_review_in_progress")),
            self.gh.index(("merge_pr", 7, None)),
        )
        self.assertFalse(any(e[0] == "close_issue" for e in self.gh.events))
        self.assertFalse(self.gh.has(("add_label", 7, stages.DEPLOY)))

    def test_transition_approved_merges_pinned_to_reviewed_sha(self):
        # The head SHA read before the agent launched must reach the merge
        # call: GitHub then rejects (409) a head that moved since instead of
        # merging unreviewed commits.
        st = IssueState(repo="o/r", issue=7)
        self.worker._transition(
            7, "pr_review", stages.Outcome(kind="approved"), st, False,
            reviewed_sha="abc123",
        )
        self.assertTrue(self.gh.has(("merge_pr", 7, "abc123")))

    def test_transition_merge_failure_escalates_instead_of_leaving_the_pr_stuck(self):
        # A failed merge (conflict, branch protection, moved head, token
        # without write access) must not leave the PR behind a busy label —
        # reconciliation only runs at startup — so it escalates with the
        # error instead of restoring the claim and re-raising.
        self.gh.merge_fails = True
        st = IssueState(repo="o/r", issue=7)
        self.worker._transition(
            7, "pr_review", stages.Outcome(kind="approved"), st, False
        )
        self.assertTrue(self.gh.has(("add_label", 7, stages.HUMAN_REVIEW)))
        self.assertTrue(
            any("merge failed" in body for kind, _i, body in self.gh.events
                if kind == "post_comment")
        )
        # The claim is not restored — the escalation replaces it.
        self.assertFalse(self.gh.has(("add_label", 7, "agent:pr_review_in_progress")))

    def test_transition_merge_rate_limit_escalates_too(self):
        # RateLimitExceeded is not a RuntimeError: an except clause that
        # only lists RuntimeError lets it escape to main and kill the
        # service instead of escalating the PR.
        self.gh.merge_error = RateLimitExceeded("giving up after repeated 403/429")
        st = IssueState(repo="o/r", issue=7)
        self.worker._transition(
            7, "pr_review", stages.Outcome(kind="approved"), st, False
        )
        self.assertTrue(self.gh.has(("add_label", 7, stages.HUMAN_REVIEW)))
        self.assertFalse(self.gh.has(("add_label", 7, "agent:pr_review_in_progress")))

    def test_transition_head_moved_requeues_for_re_review(self):
        # A 409 because the head moved is routine for Dependabot (it
        # rebases after other merges): re-queue within the retry limit so
        # the new head is re-reviewed automatically, instead of burning a
        # human on something the bot settles on its own.
        self.gh.merge_fails = True
        self.gh.head_sha = "moved999"  # what the post-merge head read returns
        st = IssueState(repo="o/r", issue=7)
        self.worker._transition(
            7, "pr_review", stages.Outcome(kind="approved"), st, False,
            reviewed_sha="abc123",
        )
        self.assertEqual(st.retries, 1)
        self.assertTrue(self.gh.has(("add_label", 7, "agent:pr_review")))  # re-queued
        self.assertFalse(self.gh.has(("add_label", 7, stages.HUMAN_REVIEW)))

    def test_head_moved_requeues_bounded_until_escalation(self):
        # "Under the retry limit" has to actually hold: _transition used to
        # reset st.retries on every non-failed outcome before the merge, so
        # a moved head re-queued from 0 forever — one full agent run per
        # cycle, never escalating. The counter now accumulates across
        # cycles; only a successful merge resets it.
        self.gh.merge_fails = True
        self.gh.head_sha = "moved999"
        st = IssueState(repo="o/r", issue=7)
        for expected in range(1, self.cfg.max_retries + 1):
            self.worker._transition(
                7, "pr_review", stages.Outcome(kind="approved"), st, False,
                reviewed_sha="abc123",
            )
            self.assertEqual(st.retries, expected)
        requeues = sum(1 for e in self.gh.events if e == ("add_label", 7, "agent:pr_review"))
        self.assertEqual(requeues, self.cfg.max_retries)  # re-queued, not escalated yet
        # One cycle past the limit: escalate instead of re-queueing again.
        self.worker._transition(
            7, "pr_review", stages.Outcome(kind="approved"), st, False,
            reviewed_sha="abc123",
        )
        self.assertTrue(self.gh.has(("add_label", 7, stages.HUMAN_REVIEW)))
        requeues = sum(1 for e in self.gh.events if e == ("add_label", 7, "agent:pr_review"))
        self.assertEqual(requeues, self.cfg.max_retries)  # no further re-queues

    def test_successful_merge_resets_the_retry_counter(self):
        # The counter's only reset is a successful merge: a PR that survived
        # earlier failures does not carry them into its next cycle.
        st = IssueState(repo="o/r", issue=7)
        st.retries = 2
        self.worker._transition(
            7, "pr_review", stages.Outcome(kind="approved"), st, False,
            reviewed_sha="abc123",
        )
        self.assertTrue(self.gh.has(("merge_pr", 7, "abc123")))
        self.assertEqual(st.retries, 0)

    def test_transition_merge_failure_without_head_move_escalates(self):
        # Same failed merge, head unchanged (conflict, branch protection,
        # permissions): escalate — a re-queue would just fail the same way.
        self.gh.merge_fails = True
        self.gh.head_sha = "abc123"  # unchanged since the review started
        st = IssueState(repo="o/r", issue=7)
        self.worker._transition(
            7, "pr_review", stages.Outcome(kind="approved"), st, False,
            reviewed_sha="abc123",
        )
        self.assertTrue(self.gh.has(("add_label", 7, stages.HUMAN_REVIEW)))
        self.assertFalse(self.gh.has(("add_label", 7, "agent:pr_review")))

    def test_transition_split_from_pr_review_escalates_instead_of_quitting(self):
        # `split` is the PO's epic outcome. Handled before the PR branch it
        # would clear the pipeline labels and the PR would silently leave
        # the pipeline; guarded to po, it is off-vocabulary here and
        # escalates without merging.
        st = IssueState(repo="o/r", issue=7)
        self.worker._transition(
            7, "pr_review", stages.Outcome(kind="split", issues=[1, 2]), st, False
        )
        self.assertTrue(self.gh.has(("add_label", 7, stages.HUMAN_REVIEW)))
        self.assertFalse(any(e[0] == "merge_pr" for e in self.gh.events))
        # The trigger label is untouched (the split branch would have
        # removed it together with the claim).
        self.assertFalse(self.gh.has(("remove_label", 7, "agent:pr_review")))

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
        # The prompt offers approved | escalated | failed; anything else
        # must not merge on a guess.
        st = IssueState(repo="o/r", issue=7)
        self.worker._transition(7, "pr_review", stages.Outcome(kind="done"), st, False)
        self.assertTrue(self.gh.has(("add_label", 7, stages.HUMAN_REVIEW)))
        self.assertFalse(any(e[0] == "merge_pr" for e in self.gh.events))

    # -- process(): merge pinning ------------------------------------------

    def test_process_pins_merge_to_head_read_before_the_run(self):
        # The head SHA is read before the agent launches and pinned into the
        # merge — the guarantee that what gets merged is exactly what was
        # reviewed, even if Dependabot force-pushes mid-run.
        self.gh.head_sha = "deadbeef"
        self._stub_spawn('AGENT_OUTCOME: {"outcome": "approved"}')
        self.worker.process(7, "pr_review")
        self.assertTrue(self.gh.has(("merge_pr", 7, "deadbeef")))

    def test_process_head_fetch_failure_takes_the_retry_path(self):
        # Without a head SHA there is nothing safe to pin the merge to: the
        # agent must not launch, and the item must not be left claimed —
        # it takes the bounded retry path instead.
        self.gh.head_fetch_error = RuntimeError("boom")
        self._stub_spawn('AGENT_OUTCOME: {"outcome": "approved"}')
        self.worker.process(7, "pr_review")
        self.assertEqual(self.spawn_calls, [])  # the agent never ran
        self.assertFalse(any(e[0] == "merge_pr" for e in self.gh.events))
        self.assertTrue(self.gh.has(("add_label", 7, "agent:pr_review")))  # re-queued
        self.assertFalse(self.gh.has(("add_label", 7, stages.HUMAN_REVIEW)))

    def test_process_head_fetch_rate_limit_takes_the_retry_path(self):
        # RateLimitExceeded is not a RuntimeError: the fetch guard must
        # list it explicitly or it would kill the service.
        self.gh.head_fetch_error = RateLimitExceeded("giving up")
        self._stub_spawn('AGENT_OUTCOME: {"outcome": "approved"}')
        self.worker.process(7, "pr_review")
        self.assertEqual(self.spawn_calls, [])
        self.assertTrue(self.gh.has(("add_label", 7, "agent:pr_review")))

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


class TestWorkerPRWorktree(unittest.TestCase):
    """PR runs happen in a throwaway detached worktree at the PR head:
    neither the branch state nor the installed dependencies (node_modules,
    .venv, ...) may leak into the shared workspace the issue stages use —
    including after a timeout or a crashed run."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="worker-pr-wt-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ws, self.default_branch, self.head_sha = _init_git_repo(self.root)
        # resolve(): the workspace is resolved before the worktree path is
        # built, and on macOS the tempdir path goes through the /var ->
        # /private/var symlink.
        self.wt_dir = self.ws.resolve().parent / f"{self.ws.name}.pr-worktrees" / "pr-7"
        self.cfg = Config(
            repositories=[RepoConfig(repo="o/r", workspace=str(self.ws))],
            runs_dir=str(self.root / "runs"),
        )
        self.state = State(str(self.root / "state.db"))
        self.addCleanup(self.state.close)
        self.repo = self.cfg.repositories[0]
        self.gh = StubGitHub()
        self.gh.head_sha = self.head_sha
        self.worker = Worker(self.cfg, self.gh, self.state, self.repo, self.ws)

    def _head_branch(self):
        proc = subprocess.run(("git", "symbolic-ref", "--short", "HEAD"),
                              cwd=self.ws, capture_output=True, text=True)
        return proc.stdout.strip()

    def test_agent_runs_in_worktree_at_pr_head_and_workspace_untouched(self):
        seen: dict = {}

        def spawn(cmd, log_path, cwd=None):
            seen["cwd"] = Path(cwd)
            seen["head"] = subprocess.run(
                ("git", "rev-parse", "HEAD"), cwd=cwd, capture_output=True, text=True
            ).stdout.strip()
            # Simulate the skill's install: artifacts inside the worktree.
            (cwd / "node_modules").mkdir()
            return ('AGENT_OUTCOME: {"outcome": "approved"}', False, 0)

        self.worker._spawn = spawn
        self.worker.process(7, "pr_review")

        self.assertEqual(seen["head"], self.head_sha)  # on the PR head
        self.assertEqual(seen["cwd"], self.wt_dir)  # in the throwaway worktree
        self.assertFalse(self.wt_dir.exists())  # removed after the run, installs and all
        self.assertEqual(self._head_branch(), self.default_branch)  # workspace untouched
        self.assertTrue(self.gh.has(("merge_pr", 7, self.head_sha)))  # pinned merge

    def test_worktree_removed_even_when_the_run_raises(self):
        # Timeout/crash semantics: the removal lives in a finally, so it
        # runs before the error propagates.
        def exploding_spawn(cmd, log_path, cwd=None):
            (cwd / "node_modules").mkdir()
            raise RuntimeError("agent exploded")

        self.worker._spawn = exploding_spawn
        with self.assertRaises(RuntimeError):
            self.worker.process(7, "pr_review")
        self.assertFalse(self.wt_dir.exists())
        self.assertEqual(self._head_branch(), self.default_branch)

    def test_stale_worktree_from_a_crash_is_replaced(self):
        # A crashed run can leave the worktree behind; the next run for the
        # same PR must drop it and reuse the slot instead of colliding.
        stale = make_pr_worktree(self.ws, 7)
        self.assertEqual(stale, self.wt_dir)
        (stale / "leftover").mkdir()

        self.worker._spawn = lambda cmd, log_path, cwd=None: (
            'AGENT_OUTCOME: {"outcome": "escalated", "detail": "x"}', False, 0
        )
        self.worker.process(7, "pr_review")
        self.assertFalse(self.wt_dir.exists())

    def test_relative_workspace_path_places_the_worktree_beside_it(self):
        # clone_root defaults to the relative "workspaces": git -C <ws>
        # worktree add <path> resolves a relative <path> against the
        # workspace, while mkdir/exists()/Popen(cwd=...) resolve it against
        # the service's cwd. Without resolving the workspace first, the
        # worktree lands inside the workspace and the run crashes on a
        # nonexistent cwd. (The fixture's origin URL is absolute, so the
        # fetch through -C works with the relative workspace path.)
        original_cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, original_cwd)

        rel_ws = Path("ws")  # the same workspace setUp built, now relative
        wt = make_pr_worktree(rel_ws, 7)
        try:
            self.assertTrue(wt.is_absolute())
            self.assertEqual(wt, self.wt_dir)  # same slot as the absolute path
            got = subprocess.run(
                ("git", "rev-parse", "HEAD"), cwd=wt, capture_output=True, text=True
            ).stdout.strip()
            self.assertEqual(got, self.head_sha)  # really at the PR head
            self.assertFalse(wt.is_relative_to(self.ws))  # beside it, not inside
        finally:
            remove_pr_worktree(rel_ws, 7)
        self.assertFalse(self.wt_dir.exists())


if __name__ == "__main__":
    unittest.main()
