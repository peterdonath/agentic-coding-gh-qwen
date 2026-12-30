// Fake-DOM check for the dashboard's live-stream renderer.
//
// Pins review round 2, finding R1-2: a tool_use event whose state reports
// status "completed" but carries a non-zero nested exit code
// (state.metadata.metadata.exit) must render as an error, matching the
// metrics parser (service/metrics.py), which counts the same event as a
// failed tool call. Also pins the per-messageID separation of opencode text
// parts from the first review round, and the review round 3 finding that
// the per-step token line must include opencode's uncached-only `tokens.input`
// plus cache reads and writes, matching the metrics parser's total.
//
// Run from the repo root:  node tests/test_dashboard.mjs

import { readFileSync } from "node:fs";
import assert from "node:assert/strict";

const html = readFileSync(new URL("../dashboard/index.html", import.meta.url), "utf8");
const match = html.match(/<script>([\s\S]*?)<\/script>/);
if (!match) {
  console.error("no <script> block found in dashboard/index.html");
  process.exit(1);
}
const script = match[1];

// -- minimal fake DOM ----------------------------------------------------

function makeEl(tag) {
  const el = {
    tagName: tag,
    children: [],
    style: {},
    dataset: {},
    className: "",
    textContent: "",
    innerHTML: "",
    scrollTop: 0,
    scrollHeight: 0,
    appendChild(child) {
      el.children.push(child);
      return child;
    },
    scrollIntoView() {},
  };
  Object.defineProperty(el, "lastChild", {
    get: () => el.children[el.children.length - 1] || null,
  });
  return el;
}

const elements = new Map();
const documentStub = {
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, makeEl("div"));
    return elements.get(id);
  },
  createElement(tag) {
    return makeEl(tag);
  },
};

// Run the page script with the trailing refresh() suspended (fetch never
// resolves) and setInterval stubbed, then grab the renderer functions.
const api = new Function(
  "document",
  "fetch",
  "EventSource",
  "setInterval",
  script + "\n;return { renderLine };"
)(documentStub, () => new Promise(() => {}), class {}, () => 0);

function renderLines(lines) {
  const out = documentStub.getElementById("stream-out");
  out.children.length = 0;
  for (const line of lines) {
    api.renderLine(typeof line === "string" ? line : JSON.stringify(line));
  }
  return out.children;
}

// -- checks ---------------------------------------------------------------

let failures = 0;
function check(name, fn) {
  try {
    fn();
    console.log(`[PASS] ${name}`);
  } catch (err) {
    failures += 1;
    console.error(`[FAIL] ${name}: ${err.message}`);
  }
}

check("tool_use with nested exit 7 renders as error (R1-2)", () => {
  const kids = renderLines([
    {
      type: "tool_use",
      part: {
        tool: "shell",
        state: {
          status: "completed",
          input: { command: "exit 7" },
          metadata: { metadata: { status: "completed", truncated: false, exit: 7 } },
        },
      },
    },
  ]);
  assert.equal(kids.length, 1);
  assert.equal(kids[0].className, "err");
  assert.match(kids[0].textContent, /^✗ shell/);
});

check("tool_use with exit 0 renders as a normal call", () => {
  const kids = renderLines([
    {
      type: "tool_use",
      part: {
        tool: "shell",
        state: { status: "completed", input: {}, metadata: { metadata: { exit: 0 } } },
      },
    },
  ]);
  assert.equal(kids[0].className, "tool");
  assert.match(kids[0].textContent, /^⚙ shell/);
});

check("tool_use with status error renders as error", () => {
  const kids = renderLines([
    { type: "tool_use", part: { tool: "bash", state: { status: "error", input: {} } } },
  ]);
  assert.equal(kids[0].className, "err");
});

check("tool_use without an exit code renders as a normal call", () => {
  const kids = renderLines([
    { type: "tool_use", part: { tool: "read", state: { status: "completed", input: {} } } },
  ]);
  assert.equal(kids[0].className, "tool");
});

check("qwen assistant tool_use still renders as a normal call", () => {
  const kids = renderLines([
    {
      type: "assistant",
      message: { content: [{ type: "tool_use", name: "read_file", input: { path: "x" } }] },
    },
  ]);
  assert.equal(kids[0].className, "tool");
});

check("text parts coalesce per messageID and separate across messages", () => {
  const kids = renderLines([
    { type: "text", part: { text: "STEP1 ", messageID: "msg_a" } },
    { type: "text", part: { text: "OK", messageID: "msg_a" } },
    { type: "text", part: { text: "STEP2 ", messageID: "msg_b" } },
  ]);
  assert.equal(kids.length, 2);
  assert.equal(kids[0].textContent, "STEP1 OK");
  assert.equal(kids[1].textContent, "STEP2 ");
});

check("step_finish token line sums input + cache read + cache write", () => {
  const kids = renderLines([
    {
      type: "step_finish",
      part: {
        reason: "stop",
        tokens: { input: 20, output: 88, reasoning: 5, cache: { read: 5122, write: 7 } },
      },
    },
  ]);
  // opencode's tokens.input counts only uncached prompt tokens; showing it
  // alone reads "tokens in 20" for a step that processed ~5,149.
  assert.equal(kids.length, 1);
  assert.match(kids[0].textContent, /tokens in 5149 \/ out 88 \/ reasoning 5/);
});

if (failures) {
  console.error(`${failures} check(s) failed`);
  process.exit(1);
}
console.log("all dashboard render checks passed");