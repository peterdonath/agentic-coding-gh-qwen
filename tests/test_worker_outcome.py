"""Outcome-fallback tests for the worker (review round 2, finding R1-1).

The unknown->failed fallback that gives marker-less runs a concrete reason
must be gated on run_metrics.is_error: a qwen result event carries subtype
"success" even on a run that simply missed the AGENT_OUTCOME marker, and
rewriting that into failed("success") inverts the reason on the retry log
and the human-escalation comment. The gate must not rest on error_message
alone — opencode type-only error events rely on the subtype fallback
(service/metrics.py: is_error=bool(error_message or error_type)).

Run from the repo root:  python -m unittest discover -v
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from service.config import Config, RepoConfig
from service.state import IssueState, State
from service.worker import Worker


def _ndjson(*events: dict) -> str:
    return "\n".join(json.dumps(ev) for ev in events)


# The reviewer's live capture of a successful qwen run: subtype "success",
# is_error false, and no AGENT_OUTCOME marker anywhere in the stream.
QWEN_SUCCESS = _ndjson(
    {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "terminal_reason": "completed",
        "duration_ms": 5608,
        "duration_api_ms": 5546,
        "num_turns": 1,
        "result": "ok",
        "usage": {
            "input_tokens": 13352,
            "output_tokens": 51,
            "cache_read_input_tokens": 417,
        },
    }
)


class TestUnknownOutcomeFallback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="worker-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _run(self, harness: str, output: str, returncode: int = 0, timed_out: bool = False):
        cfg = Config(
            repositories=[RepoConfig(repo="o/r", workspace=str(self.root))],
            harness=harness,
            runs_dir=str(self.root / "runs"),
        )
        state = State(str(self.root / "state.db"))
        self.addCleanup(state.close)
        repo = cfg.repositories[0]
        worker = Worker(cfg, gh=None, state=state, repo=repo, workspace_dir=self.root)
        # No CLI launch: feed the parser a captured/synthetic event stream.
        worker._spawn = lambda cmd, log_path, cwd=None: (output, timed_out, returncode)
        run_id = state.start_run(repo.repo, 1, "developer")
        st = IssueState(repo=repo.repo, issue=1)
        outcome, _metrics, _log_path, _timed_out = worker._run_agent(1, "developer", st, run_id)
        return outcome

    def test_qwen_success_without_marker_stays_unknown(self):
        # R1-1: without the is_error gate this run is rewritten into
        # failed("success") — the inverted reason the finding describes.
        outcome = self._run("qwen", QWEN_SUCCESS)
        self.assertEqual(outcome.kind, "unknown")
        self.assertEqual(outcome.detail, "")

    def test_qwen_error_subtype_still_surfaces(self):
        outcome = self._run(
            "qwen",
            _ndjson(
                {
                    "type": "result",
                    "subtype": "error_max_turns",
                    "is_error": True,
                    "num_turns": 30,
                    "result": "",
                    "usage": {},
                }
            ),
        )
        self.assertEqual(outcome.kind, "failed")
        self.assertEqual(outcome.detail, "error_max_turns")

    def test_opencode_type_only_error_still_surfaces(self):
        # The gate must not rest on error_message alone: an opencode error
        # event with a type but no message relies on the subtype fallback.
        outcome = self._run(
            "opencode",
            _ndjson({"type": "error", "error": {"type": "provider.no-route"}}),
        )
        self.assertEqual(outcome.kind, "failed")
        self.assertEqual(outcome.detail, "provider.no-route")

    def test_opencode_clean_run_without_marker_stays_unknown(self):
        outcome = self._run(
            "opencode",
            _ndjson(
                {
                    "type": "text",
                    "part": {"text": "done", "messageID": "m1"},
                    "timestamp": 1,
                },
                {
                    "type": "step_finish",
                    "part": {"tokens": {"input": 5, "output": 2}},
                    "timestamp": 2,
                },
            ),
        )
        self.assertEqual(outcome.kind, "unknown")

    def test_nonzero_exit_without_marker_fails_with_exit_code(self):
        # Review round 3: a CLI-level failure (bad flags, usage help, auth
        # error as plain text) emits no error event and no marker; the exit
        # code must surface instead of a bare "unknown" retry reason.
        outcome = self._run("opencode", "Usage: opencode run [options] [prompt]", returncode=1)
        self.assertEqual(outcome.kind, "failed")
        self.assertIn("exited with code 1", outcome.detail)

    def test_nonzero_exit_with_marker_respects_the_marker(self):
        outcome = self._run(
            "opencode",
            _ndjson(
                {
                    "type": "text",
                    "part": {"text": 'done\nAGENT_OUTCOME: {"outcome": "done"}', "messageID": "m1"},
                    "timestamp": 1,
                },
                {
                    "type": "step_finish",
                    "part": {"tokens": {"input": 1, "output": 2}},
                    "timestamp": 2,
                },
            ),
            returncode=1,
        )
        self.assertEqual(outcome.kind, "done")

    def test_timeout_keeps_its_own_reason(self):
        # Killed on timeout (SIGKILL -> negative returncode); the transition
        # layer attributes the timeout, so the exit code must not rewrite it.
        outcome = self._run("opencode", "", returncode=-9, timed_out=True)
        self.assertEqual(outcome.kind, "unknown")


if __name__ == "__main__":
    unittest.main()