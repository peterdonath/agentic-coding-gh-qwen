"""Parse qwen stream-json events and render per-run metrics comments.

qwen is invoked with `-o stream-json`: one JSON event per line, ending with a
`result` event that carries usage, tool-call stats, and timings. The metrics
comment posted to the issue is rendered from the parsed events — agents cannot
know their own token counts, so the service reports them.

Note: qwen 0.30.x dropped the `stats` field from the result event. The model
name then rides on the `system` init event and every `assistant` message
(`message.model`), and tool calls are counted from `tool_use` / `tool_result`
blocks in the stream. Reasoning tokens only exist in the old `stats` shape.
The parser handles both shapes.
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
    # Model name and tool-call counts, gathered from the event stream:
    # qwen >= 0.30 dropped `stats` from the result event, but the model rides
    # on the system init event and every assistant message, and tool calls
    # appear as tool_use / tool_result blocks.
    model_names: list[str] = []
    tool_calls = 0
    tool_calls_fail = 0
    for ev in events:
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get("type")
        if ev_type == "result":
            result = ev
        elif ev_type == "system":
            _add_name(model_names, ev.get("model"))
        elif ev_type == "assistant":
            msg = ev.get("message") or {}
            _add_name(model_names, msg.get("model"))
            for block in msg.get("content", []):
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    texts.append(block.get("text", ""))
                elif block.get("type") == "tool_use":
                    tool_calls += 1
        elif ev_type == "user":
            for block in (ev.get("message") or {}).get("content", []):
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_result"
                    and block.get("is_error")
                ):
                    tool_calls_fail += 1

    if result is not None and result.get("result"):
        texts.insert(0, str(result["result"]))
    return "\n".join(texts), _metrics_from_result(
        result, model_names, tool_calls, tool_calls_fail
    )


def _add_name(names: list[str], name: object) -> None:
    if isinstance(name, str) and name and name not in names:
        names.append(name)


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


def _metrics_from_result(
    res: dict | None,
    event_models: list[str],
    event_tool_calls: int,
    event_tool_calls_fail: int,
) -> RunMetrics | None:
    if not isinstance(res, dict):
        return None
    usage = res.get("usage") or {}
    # `stats` only exists on qwen <= 0.29.x result events; reasoning tokens
    # have no other source in the stream.
    stats = res.get("stats") or {}
    models = stats.get("models") or {}

    reasoning_tokens = 0
    cached_from_stats = 0
    for m in models.values():
        toks = (m or {}).get("tokens") or {}
        reasoning_tokens += int(toks.get("thoughts") or 0)
        cached_from_stats += int(toks.get("cached") or 0)

    tools = stats.get("tools") or {}
    if tools:
        tool_calls = int(tools.get("totalCalls") or 0)
        tool_calls_ok = int(tools.get("totalSuccess") or 0)
        tool_calls_fail = int(tools.get("totalFail") or 0)
    else:
        tool_calls = event_tool_calls
        tool_calls_fail = min(event_tool_calls_fail, tool_calls)
        tool_calls_ok = tool_calls - tool_calls_fail

    return RunMetrics(
        model=", ".join(event_models or list(models)) or None,
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cached_tokens=int(usage.get("cache_read_input_tokens") or cached_from_stats),
        reasoning_tokens=reasoning_tokens,
        tool_calls=tool_calls,
        tool_calls_ok=tool_calls_ok,
        tool_calls_fail=tool_calls_fail,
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