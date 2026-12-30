"""Parser, harness-command, and config-validation tests (review round 3).

Every round-1 fix lived in parse_opencode_output — token summing (input plus
cache reads and writes, matching qwen's usage.input_tokens semantics), nested
exit-code failures, newline text joining, duration from event timestamps —
and none of it was committed: reverting any of it kept the suite green. These
checks pin the parser against captured event shapes (including the reviewer's
`exit 7` + second-step cache capture), both harnesses' command building, and
the harness validation in config.load.

Run from the repo root:  python -m unittest discover -v
"""

from __future__ import annotations

import json
import tempfile
import textwrap
import unittest
from pathlib import Path

from service.config import AgentConfig, Config, load
from service.harness import OpencodeHarness, QwenHarness, get_harness
from service.metrics import parse_opencode_output, parse_qwen_output


def _ndjson(*events: dict) -> str:
    return "\n".join(json.dumps(ev) for ev in events)


# The reviewer's live capture, stitched from the round-1/round-3 findings:
# a shell tool reporting status "completed" with a nested exit code 7, a
# first step measuring input: 24 / cache.read: 4993, and a second step
# measuring input: 20 / cache.read: 5122. The cache.write: 900 is synthetic
# (the reviewer's llama.cpp captures always had write: 0) and exists to pin
# that cache writes count toward the prompt-size total too.
OPENCODE_CAPTURE = _ndjson(
    {"type": "step_start", "timestamp": 1000},
    {
        "type": "text",
        "part": {"text": "I'll run the command.", "messageID": "msg_a"},
        "timestamp": 1010,
    },
    {
        "type": "tool_use",
        "part": {
            "tool": "shell",
            "messageID": "msg_a",
            "state": {
                "status": "completed",
                "input": {"command": "exit 7"},
                "metadata": {"metadata": {"status": "completed", "truncated": False, "exit": 7}},
            },
        },
        "timestamp": 1020,
    },
    {
        "type": "step_finish",
        "part": {
            "reason": "tool_use",
            "tokens": {"input": 24, "output": 504, "reasoning": 0, "cache": {"read": 4993, "write": 0}},
        },
        "timestamp": 1030,
    },
    {
        "type": "text",
        "part": {"text": "The command failed.", "messageID": "msg_b"},
        "timestamp": 1040,
    },
    {
        "type": "step_finish",
        "part": {
            "reason": "stop",
            "tokens": {"input": 20, "output": 88, "reasoning": 0, "cache": {"read": 5122, "write": 900}},
        },
        "timestamp": 1050,
    },
)


def _tool_event(exit_code) -> str:
    return _ndjson(
        {
            "type": "tool_use",
            "part": {
                "tool": "shell",
                "state": {
                    "status": "completed",
                    "input": {},
                    "metadata": {"metadata": {"exit": exit_code}},
                },
            },
            "timestamp": 1,
        }
    )


class TestParseOpencodeOutput(unittest.TestCase):
    def test_captured_run(self):
        text, m = parse_opencode_output(OPENCODE_CAPTURE)
        # Parts arrive complete and each `text` event is a separate message:
        # joining with "" would glue them ("I'll run the command.The command
        # failed."), which corrupts the text the outcome marker is scanned
        # from.
        self.assertEqual(text, "I'll run the command.\nThe command failed.")
        # The nested exit code counts as a tool-call failure even though the
        # tool reports status "completed".
        self.assertEqual(m.tool_calls, 1)
        self.assertEqual(m.tool_calls_fail, 1)
        self.assertEqual(m.tool_calls_ok, 0)
        # "Input tokens" reports the true prompt size in both harnesses:
        # opencode's input counts only uncached tokens, so cache reads and
        # writes are added — (24+4993+0) + (20+5122+900).
        self.assertEqual(m.input_tokens, 11059)
        self.assertEqual(m.output_tokens, 592)
        self.assertEqual(m.cached_tokens, 10115)  # reads only, a subset of the total
        self.assertEqual(m.turns, 2)
        self.assertEqual(m.duration_ms, 50)  # epoch-ms timestamps span the run
        self.assertFalse(m.is_error)
        self.assertEqual(m.subtype, "")

    def test_error_event_surfaces_type_and_message(self):
        stream = _ndjson(
            {"type": "error", "error": {"type": "provider.no-route", "message": "Model unavailable: x"}}
        )
        _text, m = parse_opencode_output(stream)
        # Error-only streams still yield metrics: the worker's is_error gate
        # depends on them.
        self.assertTrue(m.is_error)
        self.assertEqual(m.subtype, "provider.no-route")
        self.assertEqual(m.error_message, "Model unavailable: x")

    def test_type_only_error_keeps_subtype_without_message(self):
        stream = _ndjson({"type": "error", "error": {"type": "provider.no-route"}})
        _text, m = parse_opencode_output(stream)
        self.assertTrue(m.is_error)
        self.assertEqual(m.subtype, "provider.no-route")
        self.assertEqual(m.error_message, "")

    def test_stream_without_meaningful_events_yields_no_metrics(self):
        # Only step_start events: no metrics to report, and posting a
        # "0 tokens, 0.0 s" comment on every retry would be noise. The qwen
        # parser likewise returns None without a result event.
        self.assertEqual(parse_opencode_output(_ndjson({"type": "step_start", "timestamp": 1})), ("", None))
        self.assertEqual(parse_opencode_output(""), ("", None))
        self.assertEqual(parse_opencode_output("Usage: opencode run [options]"), ("", None))

    def test_exit_code_parity_with_the_dashboard(self):
        # A boolean is not an exit code (isinstance(True, int) holds in
        # Python, but the dashboard's typeof check rejects it); integral
        # floats are codes, like 7.0.
        self.assertEqual(parse_opencode_output(_tool_event(True))[1].tool_calls_fail, 0)
        self.assertEqual(parse_opencode_output(_tool_event(False))[1].tool_calls_fail, 0)
        self.assertEqual(parse_opencode_output(_tool_event(0))[1].tool_calls_fail, 0)
        self.assertEqual(parse_opencode_output(_tool_event(7))[1].tool_calls_fail, 1)
        self.assertEqual(parse_opencode_output(_tool_event(7.0))[1].tool_calls_fail, 1)


class TestParseQwenOutput(unittest.TestCase):
    def test_current_shape_without_stats(self):
        stream = _ndjson(
            {"type": "system", "subtype": "init", "model": "qwen3-coder"},
            {
                "type": "assistant",
                "message": {
                    "model": "qwen3-coder",
                    "content": [
                        {"type": "text", "text": "working"},
                        {"type": "tool_use", "name": "run_shell_command"},
                    ],
                },
            },
            {"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True}]}},
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "num_turns": 2,
                "duration_ms": 1234,
                "duration_api_ms": 1000,
                "result": 'AGENT_OUTCOME: {"outcome": "done"}',
                "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 50},
            },
        )
        text, m = parse_qwen_output(stream)
        self.assertIn("AGENT_OUTCOME", text)
        self.assertEqual(m.model, "qwen3-coder")
        self.assertEqual((m.input_tokens, m.output_tokens, m.cached_tokens), (100, 20, 50))
        self.assertEqual((m.tool_calls, m.tool_calls_ok, m.tool_calls_fail), (1, 0, 1))
        self.assertEqual((m.turns, m.duration_ms, m.duration_api_ms), (2, 1234, 1000))
        self.assertFalse(m.is_error)
        self.assertEqual(m.subtype, "success")

    def test_legacy_shape_with_stats(self):
        stream = _ndjson(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "num_turns": 3,
                "duration_ms": 900,
                "duration_api_ms": 800,
                "result": "",
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "stats": {
                    "models": {"m1": {"tokens": {"thoughts": 7, "cached": 3}}},
                    "tools": {"totalCalls": 4, "totalSuccess": 3, "totalFail": 1},
                },
            }
        )
        _text, m = parse_qwen_output(stream)
        self.assertEqual((m.tool_calls, m.tool_calls_ok, m.tool_calls_fail), (4, 3, 1))
        self.assertEqual(m.reasoning_tokens, 7)
        self.assertEqual(m.cached_tokens, 3)  # from stats when usage lacks the field
        self.assertEqual(m.model, "m1")

    def test_no_result_event_yields_no_metrics(self):
        self.assertEqual(parse_qwen_output(""), ("", None))


class TestHarnessCommands(unittest.TestCase):
    def setUp(self):
        self.cfg = Config(
            repositories=[], qwen_bin="/usr/bin/qwen", opencode_bin="/usr/bin/opencode"
        )

    def test_qwen_build_cmd(self):
        cmd = QwenHarness().build_cmd(self.cfg, AgentConfig(), "PROMPT")
        self.assertEqual(cmd, ["/usr/bin/qwen", "-y", "-o", "stream-json", "-p", "PROMPT"])
        cmd = QwenHarness().build_cmd(self.cfg, AgentConfig(model="m1"), "PROMPT")
        self.assertEqual(cmd, ["/usr/bin/qwen", "-m", "m1", "-y", "-o", "stream-json", "-p", "PROMPT"])

    def test_opencode_build_cmd(self):
        cmd = OpencodeHarness().build_cmd(self.cfg, AgentConfig(), "PROMPT")
        self.assertEqual(
            cmd, ["/usr/bin/opencode", "run", "--format", "json", "--auto", "--standalone", "PROMPT"]
        )
        cmd = OpencodeHarness().build_cmd(self.cfg, AgentConfig(model="p/m#v"), "PROMPT")
        # The prompt stays the last argument.
        self.assertEqual(
            cmd,
            ["/usr/bin/opencode", "run", "--format", "json", "--auto", "--standalone",
             "--model", "p/m#v", "PROMPT"],
        )

    def test_get_harness(self):
        self.assertIsInstance(get_harness(Config(harness="qwen")), QwenHarness)
        self.assertIsInstance(get_harness(Config(harness="opencode")), OpencodeHarness)
        with self.assertRaises(ValueError):
            get_harness(Config(harness="bogus"))


class TestConfigHarnessValidation(unittest.TestCase):
    def _load(self, yaml_text: str) -> Config:
        tmp = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        self.addCleanup(Path(tmp.name).unlink)
        tmp.write(textwrap.dedent(yaml_text))
        tmp.close()
        return load(tmp.name)

    def test_valid_harness_loads(self):
        cfg = self._load(
            """
            repositories:
              - repo: o/r
                workspace: /tmp
            harness: opencode
            """
        )
        self.assertEqual(cfg.harness, "opencode")

    def test_invalid_harness_is_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._load(
                """
                repositories:
                  - repo: o/r
                    workspace: /tmp
                harness: bogus
                """
            )
        self.assertIn("harness must be one of", str(ctx.exception))

    def test_default_harness_is_qwen(self):
        cfg = self._load(
            """
            repositories:
              - repo: o/r
                workspace: /tmp
            """
        )
        self.assertEqual(cfg.harness, "qwen")


if __name__ == "__main__":
    unittest.main()