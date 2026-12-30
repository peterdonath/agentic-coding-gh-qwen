"""Parse agent stream output and render per-run metrics comments.

Each harness runs headless with newline-delimited JSON events on stdout, and
the metrics comment posted to the issue is rendered from the parsed events —
agents cannot know their own token counts, so the service reports them.

qwen (`-o stream-json`) ends with a `result` event that carries usage,
tool-call stats, and timings. Note: qwen 0.30.x dropped the `stats` field from
the result event. The model name then rides on the `system` init event and
every `assistant` message (`message.model`), and tool calls are counted from
`tool_use` / `tool_result` blocks in the stream. Reasoning tokens only exist
in the old `stats` shape. The parser handles both shapes.

opencode (`run --format json`) has no aggregate result event: `text` events
carry complete assistant-text parts (opencode emits each part whole, not as
streaming deltas), `tool_use` events carry tool calls with their final state,
`step_finish` events carry per-step token counts, and `error` events surface
failures (e.g. an unavailable model). Tokens are summed across steps and wall
time is derived from event timestamps.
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
    # Harness-reported failure (e.g. an opencode `error` event); not part of
    # the metrics comment, but used to give the retry/escalation path a
    # concrete reason when the agent never emitted an outcome marker.
    error_message: str = ""


def parse_qwen_output(output: str) -> tuple[str, RunMetrics | None]:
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


def parse_opencode_output(output: str) -> tuple[str, RunMetrics | None]:
    """Parse opencode's `run --format json` event stream.

    Returns (text_to_scan_for_the_outcome_marker, metrics_or_None). Event
    shapes (opencode v2.x):

    - `text`: a complete assistant-text part in `part.text` — opencode emits
      each part whole (one event per message part, `part.messageID` naming
      the message), not as streaming deltas
    - `tool_use`: one tool call in `part` (`part.tool`, `part.state.status`,
      `part.state.input`)
    - `step_finish`: per-step usage in `part.tokens` and `part.cost`
    - `error`: failure in `error.type` / `error.message`

    There is no aggregate result event, so tokens are summed across steps,
    turns are counted as steps, and wall time spans the event timestamps.
    The event stream carries no model name; the worker falls back to the
    configured model for the metrics comment.
    """
    events = _parse_events(output)
    if events is None:
        return "", None

    texts: list[str] = []
    tool_calls = 0
    tool_calls_fail = 0
    tokens_in = 0
    tokens_out = 0
    reasoning_tokens = 0
    cached_tokens = 0
    steps = 0
    first_ts = 0
    last_ts = 0
    error_type = ""
    error_message = ""
    # Whether the stream carried any event the metrics could describe. A
    # stream of only `step_start` events (or non-JSON noise) would otherwise
    # yield an all-zero RunMetrics, and every retry would post a "0 tokens,
    # 0.0 s" comment; the qwen parser likewise returns None without a result
    # event. Error-only streams still yield metrics — the worker's is_error
    # gate depends on them.
    saw_activity = False

    for ev in events:
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get("type")
        part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
        ts = ev.get("timestamp")
        if isinstance(ts, (int, float)):
            if not first_ts:
                first_ts = ts
            last_ts = ts

        if ev_type == "text":
            saw_activity = True
            texts.append(str(part.get("text") or ""))
        elif ev_type == "tool_use":
            saw_activity = True
            # One event per tool call. state.status "error" covers tool-level
            # failures, but a shell command that exits non-zero still reports
            # the tool "completed" — the exit code is nested in
            # state.metadata.metadata.exit. Count both as failures so the
            # metrics comment doesn't read "0 failed" over failing commands.
            tool_calls += 1
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            exit_code = _tool_exit_code(state)
            if state.get("status") == "error" or (exit_code is not None and exit_code != 0):
                tool_calls_fail += 1
        elif ev_type == "step_finish":
            steps += 1
            saw_activity = True
            toks = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
            cache = toks.get("cache") if isinstance(toks.get("cache"), dict) else {}
            # opencode's `input` counts only uncached prompt tokens, unlike
            # qwen's usage.input_tokens, which includes cache reads and cache
            # creation. Add both cache fields so "Input tokens" reports the
            # true prompt size in both harnesses; the cached row stays
            # read-only (an accurate subset in both, matching qwen's
            # usage.cache_read_input_tokens).
            tokens_in += (
                int(toks.get("input") or 0)
                + int(cache.get("read") or 0)
                + int(cache.get("write") or 0)
            )
            tokens_out += int(toks.get("output") or 0)
            reasoning_tokens += int(toks.get("reasoning") or 0)
            cached_tokens += int(cache.get("read") or 0)
        elif ev_type == "error":
            saw_activity = True
            err = ev.get("error") if isinstance(ev.get("error"), dict) else {}
            error_type = str(err.get("type") or "")
            error_message = str(err.get("message") or "")

    if not saw_activity:
        return "", None

    duration_ms = max(0, int(last_ts - first_ts)) if last_ts > first_ts else 0
    metrics = RunMetrics(
        model=None,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
        cached_tokens=cached_tokens,
        reasoning_tokens=reasoning_tokens,
        tool_calls=tool_calls,
        tool_calls_ok=tool_calls - tool_calls_fail,
        tool_calls_fail=tool_calls_fail,
        turns=steps,
        duration_ms=duration_ms,
        duration_api_ms=0,  # no separate API-time figure in the event stream
        is_error=bool(error_message or error_type),
        subtype=error_type,
        error_message=error_message,
    )
    # Parts arrive complete and each `text` event is a separate message, so
    # join with newlines (as the qwen parser does); joining with "" would
    # glue distinct messages together.
    return "\n".join(texts), metrics


def _add_name(names: list[str], name: object) -> None:
    if isinstance(name, str) and name and name not in names:
        names.append(name)


def _tool_exit_code(state: dict) -> int | None:
    """A tool call's exit code when the harness reports one, else None.

    opencode's shell tools nest it as `state.metadata.metadata.exit`; a
    non-zero exit means the command failed even though the tool itself
    reports status "completed". Booleans are rejected (isinstance(True, int)
    holds in Python, but a boolean is not an exit code — and the dashboard's
    typeof check rejects it too); integral floats are accepted so the two
    surfaces agree on values like 7.0.
    """
    meta = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
    inner = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
    code = inner.get("exit")
    if isinstance(code, bool):
        return None
    if isinstance(code, int):
        return code
    if isinstance(code, float) and code.is_integer():
        return int(code)
    return None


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
    ]
    if m.duration_api_ms:
        # opencode's event stream has no separate API-time figure.
        lines.append(f"| API time | {m.duration_api_ms / 1000:.1f} s |")
    return "\n".join(lines)