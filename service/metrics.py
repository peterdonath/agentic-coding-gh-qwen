"""Parse qwen stream-json events and render per-run metrics comments.

qwen is invoked with `-o stream-json`: one JSON event per line, ending with a
`result` event that carries usage, per-model stats (including reasoning
tokens), tool-call counts, and timings. The metrics comment posted to the
issue is rendered from that event — agents cannot know their own token
counts, so the service reports them.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass
class RunMetrics:
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    tool_calls: int = 0
    tool_calls_ok: int = 0
    tool_calls_fail: int = 0
    turns: int = 0
    duration_ms: int = 0
    duration_api_ms: int = 0
    is_error: bool = False
    subtype: str = ""


def parse_run_output(output: str) -> tuple[str, RunMetrics | None]:
    """Parse qwen's stream-json output.

    Returns (text_to_scan_for_the_outcome_marker, metrics_or_None). Falls
    back to a whole-array JSON parse for `-o json`-style buffered output.
    """
    events = _parse_events(output)
    if events is None:
        return "", None

    texts: list[str] = []
    result: dict | None = None
    for ev in events:
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "result":
            result = ev
        elif ev.get("type") == "assistant":
            for block in (ev.get("message") or {}).get("content", []):
                if isinstance(block, dict) and block.get("type") == "text":
                    texts.append(block.get("text", ""))

    if result is not None and result.get("result"):
        texts.insert(0, str(result["result"]))
    return "\n".join(texts), _metrics_from_result(result)


def _parse_events(output: str) -> list | None:
    raw = output.strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return data
    except json.JSONDecodeError:
        pass
    events = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events or None


def _metrics_from_result(res: dict | None) -> RunMetrics | None:
    if not isinstance(res, dict):
        return None
    usage = res.get("usage") or {}
    stats = res.get("stats") or {}
    models = stats.get("models") or {}

    reasoning_tokens = 0
    cached_from_stats = 0
    model_names: list[str] = []
    for name, m in models.items():
        model_names.append(name)
        toks = (m or {}).get("tokens") or {}
        reasoning_tokens += int(toks.get("thoughts") or 0)
        cached_from_stats += int(toks.get("cached") or 0)

    tools = stats.get("tools") or {}
    return RunMetrics(
        model=", ".join(model_names) or None,
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cached_tokens=int(usage.get("cache_read_input_tokens") or cached_from_stats),
        reasoning_tokens=reasoning_tokens,
        tool_calls=int(tools.get("totalCalls") or 0),
        tool_calls_ok=int(tools.get("totalSuccess") or 0),
        tool_calls_fail=int(tools.get("totalFail") or 0),
        turns=int(res.get("num_turns") or 0),
        duration_ms=int(res.get("duration_ms") or 0),
        duration_api_ms=int(res.get("duration_api_ms") or 0),
        is_error=bool(res.get("is_error")),
        subtype=str(res.get("subtype") or ""),
    )


def render_metrics_comment(
    stage: str, outcome_kind: str, m: RunMetrics, effort: str | None = None
) -> str:
    lines = [
        f"## Agent run — {stage}",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Outcome | {outcome_kind} |",
        f"| Model | {m.model or 'unknown'} |",
        f"| Reasoning effort | {effort or 'default'} |",
        f"| Input tokens | {m.input_tokens:,} |",
        f"| Output tokens | {m.output_tokens:,} |",
        f"| Cached input tokens | {m.cached_tokens:,} |",
        f"| Reasoning tokens | {m.reasoning_tokens:,} |",
        f"| Tool calls | {m.tool_calls} ({m.tool_calls_ok} ok, {m.tool_calls_fail} failed) |",
        f"| Turns | {m.turns} |",
        f"| Wall time | {m.duration_ms / 1000:.1f} s |",
        f"| API time | {m.duration_api_ms / 1000:.1f} s |",
    ]
    return "\n".join(lines)