# Design: Label-Driven Agentic Delivery Pipeline

## Overview

GitHub issues act as the task queue ("leader board"). A single long-running
orchestration service polls the GitHub API for issues carrying `agent:*` labels
and executes each pipeline stage by launching the configured agent harness
headless — Qwen Code (`qwen -p`) by default, or OpenCode (`opencode run`) via
the `harness` config key — with the matching skill from `skills/`.

The service runs on a dedicated host (VM, server, or container) with network
access to GitHub. Connectivity is strictly outbound: the service polls
GitHub; nothing is exposed inbound. No GitHub Actions, no tunnels, no
self-hosted runners.

## Pipeline

```
issue created by user
  → user adds agent:po
  → PO agent            (business requirements)
  → architect agent     (software architecture + implementation plan)
  → developer agent     (implements, opens PR)
  → reviewer agent      (reviews PR) ⇄ developer (review loop, capped)
       ├─ approved  → squash-merge, close issue, add agent:deploy
       └─ deadlock  → agent:human_review_needed
  → deployer stage      (runs configured deploy command)

PR labeled agent:pr_review (e.g. Dependabot via dependabot.yml)
  → pr-review agent     (reviews the diff, runs the tests on the PR head)
       ├─ approved  → squash-merge (no deploy: deployment stays issue-driven)
       └─ escalated → agent:human_review_needed
```

Each stage may enter a `needs_info` state, posting questions as an issue
comment and waiting for the user to answer and restore the trigger label.

## Label state machine

| Label | Set by | Meaning / transition |
|---|---|---|
| `agent:po` | user | PO agent should pick up the issue |
| `agent:po_in_progress` | service | PO agent is working (claim) |
| `agent:po_needs_info` | PO agent | questions posted; waiting for user |
| `agent:architect` | PO agent / service | Architect should pick up |
| `agent:architect_in_progress` | service | Architect is working |
| `agent:architect_needs_info` | architect agent | questions posted; waiting for user |
| `agent:developer` | architect agent / reviewer | Developer should implement |
| `agent:developer_in_progress` | service | Developer is working |
| `agent:reviewer` | developer agent | Reviewer should review the PR |
| `agent:reviewer_in_progress` | service | Reviewer is working |
| `agent:pr_review` | user / Dependabot | PR-review agent should pick up the PR |
| `agent:pr_review_in_progress` | service | PR-review agent is working (claim) |
| `agent:deploy` | service (on merge) | Deployer should run |
| `agent:human_review_needed` | service / any agent | Escalation; waits for a human |

### Transitions

- **Claim**: the worker removes the trigger label and adds the matching
  `*_in_progress` label. If the swap fails (label already gone — a human
  intervened), the issue is skipped.
- **PO done** → `agent:architect`. **Architect done** → `agent:developer`.
- **Architect subtask breakdown**: when a story's implementation is too
  large, the architect may create subtask issues linked to the story (no
  `agent:*` labels). The story remains the pipeline unit; the developer
  implements the subtasks in order and closes each as its work lands.
- **PO split (epic)**: the PO decomposes the epic into story issues (created
  via `gh issue create`, no `agent:*` labels — the user triages stories into
  the pipeline), reports their numbers in `AGENT_OUTCOME`, and removes the
  epic's pipeline labels. **The service then makes each story a native
  sub-issue of the epic** (`GitHub.link_sub_issue`, idempotent). The links are
  deliberately not left to the agent: two PO runs signalled `split` without
  linking a single story, and an unlinked epic shows no progress and cannot be
  told apart from one that was never split. A link failure is logged, not
  escalated — re-running the PO stage would duplicate the stories. The epic
  itself never travels the pipeline; it stays open until all its stories are
  closed, then a human closes it.
- **Developer done** → PR opened, `agent:reviewer`.
- **Reviewer approved** → service removes `agent:reviewer_in_progress`
  (before the merge, so the claim label can never outlive the run; restored
  if the merge itself fails), squash-merges with `delete_branch: true`,
  closes the issue (**idempotent** — the PR's `Closes #N` usually
  auto-closes it at merge time, and a blind close-PATCH would 422), then
  adds `agent:deploy`. Because the issue is closed at that point, the
  poller picks the deploy trigger up from **closed** issues too.
- **Reviewer requested changes** → `agent:developer` with round counter
  incremented. Round counter exceeds configured cap `X` →
  `agent:human_review_needed`.
- **PR review approved** → the pr-review stage has no dev⇄review loop
  (Dependabot won't respond to change requests): the service reads the PR's
  head SHA **before** the agent launches, and `approved` makes it remove
  `agent:pr_review_in_progress` (before the merge, so the claim label can
  never outlive the run), then squash-merge with `delete_branch: true`
  **pinned to that SHA** — Dependabot rebase/force-push on its own, and a
  head that moved during the review is rejected with 409 instead of merging
  unreviewed commits. A moved head is routine, so it re-queues the PR and
  the new head is re-reviewed automatically — the retry counter accumulates
  across cycles and only a successful merge resets it, so the loop is
  bounded;
  any other merge failure (conflict, branch protection, token without write
  access, rate limit) escalates to `agent:human_review_needed` with the
  error rather than leaving the PR stuck behind a busy label —
  reconciliation only runs at startup, and those failures are not something
  a re-queue fixes. No issue close (a merged
  PR leaves the open list by itself) and no deploy label — deployment stays
  issue-driven. `escalated` goes straight to `agent:human_review_needed`
  without burning retries; `failed`/`unknown` keep the standard bounded
  retry path — the pr-review skill reports `failed` (not `escalated`) when
  it sees the head move mid-run, taking the same bounded re-queue; any
  other outcome (including `split`, which is PO-only) is off-vocabulary and
  escalates without merging.
- **needs_info re-pickup**: if an agent finds no new user comment since its
  question, it re-asks once, then escalates to `agent:human_review_needed`.

## Service mechanics

### Poller

- Polls every 30–60 s (configurable): one batched REST call listing open
  issues, filtered locally by `agent:*` labels. Well within the 5,000
  req/h authenticated limit; uses `If-None-Match`/ETag where possible and
  honors `Retry-After` on 403/429.
- **Single pass, routed by kind**: the issues endpoint also returns PRs, so
  one sweep covers both — items carrying `agent:pr_review` route to the
  PR-review stage, issue triggers to the issue pipeline. A PR labeled with
  an issue trigger (or an issue labeled `agent:pr_review`) is not picked up;
  issue/PR numbers share one per-repo sequence, so the queue stays
  collision-free. The deploy sweep stays issue-only (deploy triggers apply
  to closed issues).
- **FIFO**: eligible items processed in number order, one at a time —
  issues and PRs interleave by number order (the shared sequence makes this
  deterministic, not a bug).

### Worker

- Single worker process, serialized by an internal lock — label swaps are not
  atomic on the GitHub side, so exactly one claimer is required.
- Executes the stage skill via the configured **agent harness** (see
  `service/harness.py`) in the repository checkout — PR stages run in a
  per-PR detached worktree instead (see Branch strategy) — passing issue
  number, PR number (if any), and round count in the prompt. The harness
  adapter is the
  only harness-specific code in the service: it builds the CLI invocation and
  parses the event stream; everything else (labels, GitHub, state, skills
  prompt) is harness-agnostic.
- Both harnesses run headless with auto-approval (qwen's `-y`, opencode's
  `--auto`) so the agent can edit, test, commit, push, and open PRs without
  interactive approvals.
- Each stage may run with a **different model and reasoning effort**,
  resolved from the `agents:` config section (see Configuration); the harness
  translates that config into the corresponding CLI flags at invocation time.
  Model ids are harness-specific (qwen model names vs opencode's
  `provider/model#variant`).
- Agent output is streamed: qwen runs with `-o stream-json` and opencode with
  `run --format json` (live JSONL events in both cases) and the worker writes
  every line to a per-run log file
  (`runs/<repo-slug>/issue-<n>-<stage>-<ts>.log`). This is a prerequisite
  for the dashboard (see Roadmap) and the source of run metrics (below).
- **Run metrics**: after each run the service parses the event stream and
  posts a metrics comment to the issue — model used, configured reasoning
  effort, input/output/cached/reasoning token counts, tool-call counts,
  turns, and wall/API time (`service/metrics.py`). The two event shapes
  differ: qwen ends with an aggregate `result` event; opencode reports
  per-step token counts on `step_finish` events (summed by the parser), no
  model name (the configured model is used), and no separate API time.
  Agents cannot observe their own token usage, so the service reports it;
  posting is best-effort and never breaks the pipeline.

### Outcome contract

The agent's final output must end with a machine-readable marker line:

```
AGENT_OUTCOME: {"outcome": "done"|"needs_info"|"failed", "detail": "..."}
```

(the reviewer stage uses `approved` / `changes_requested` and may include
`"pr": <number>`; the pr-review stage uses `approved` / `escalated` /
`failed` — a head that moves mid-run reports `failed`, which re-queues
instead of escalating; the PO
stage may use `split` with `"issues": [...]` when it decomposes an epic into
story issues). `escalated` is a valid kind for **any** stage: a deliberate
"needs a human" verdict escalates immediately, without burning retries. The
worker parses the last marker from
the run output; a missing or unparseable marker is treated as `failed`. The
prompt template that imposes this contract lives in the worker, so skills
stay label-agnostic — with one exception: after an epic split the PO removes
the epic's own pipeline labels (idempotently re-cleared by the worker on the
`split` outcome).

### Durability

- **Retry counter and review round count** live in a local sqlite database
  (`state.db`: `runs` history + per-issue counters). They survive restarts and
  don't pollute the label space or issue threads; escalations still post
  human-readable diagnostic comments.
- **Failure policy**: bounded retries per stage (`N`, configurable); on
  exhaustion or hard error, label the issue `agent:human_review_needed` with
  a diagnostic comment.
- **Startup reconciliation**: on boot, mark orphaned `running` rows as
  `killed`, scan for stale `*_in_progress` issues **and PRs** (crash
  leftovers), and re-queue them to the trigger label — escalating to
  `agent:human_review_needed` after `MAX_STALE_CLAIMS` repeated stale passes.

### Configuration

YAML config file. **Multiple repositories** are watched via a
`repositories:` list; each entry needs `repo` plus one workspace mode:

| Key | Meaning |
|---|---|
| `repositories[].repo` | target repository (`owner/name`) |
| `repositories[].workspace` | existing checkout path on the host, **or** |
| `repositories[].clone` | `true` → the service clones into `clone_root/<owner>__<repo>` |
| `repositories[].url` | optional clone URL (default `https://github.com/<repo>.git`) |
| `repositories[].deploy_command` | command the deployer stage runs for this repo |
| `clone_root` | directory for service-managed clones (default `workspaces`) |
| `poll_interval_seconds` | poll frequency (default 60) |
| `max_retries` | retries per stage before escalation (`N`) |
| `max_review_rounds` | dev⇄review loop cap (`X`) |
| `agent_timeout_seconds` | kill a stage run exceeding this |
| `harness` | agent CLI that executes the stages: `qwen` (default) or `opencode` |
| `agents` | per-stage model / reasoning-effort overrides (below) |

The legacy single-repo form (top-level `repo`/`workspace`/`deploy_command`)
is still accepted.

**Workspace handling**: see "Branch strategy" below — the service syncs the
workspace before PO-stage runs only, and never resets it.

## Branch strategy

Branch handling is spread across the service and the skills; this section
consolidates it.

### Entering the pipeline: PO syncs the workspace

The **PO is the first stage of every pipeline pass**, so workspace hygiene
belongs to it: before a PO run the service best-effort syncs the checkout —
`git fetch --prune`, `git checkout <default-branch>`, `git pull --ff-only`
(`service/workspace.py`). The default branch is resolved via
`origin/HEAD`, falling back to `main`/`master`. The sync never resets or
cleans, so unpushed work from an interrupted run survives; failures are
logged as warnings and the run proceeds. Later stages are **not** force-checked-out —
they build on whatever git state the previous stage left, which is what lets
the developer's branch persist across review rounds.

**PR stages run in a throwaway worktree**: the pr-review skill installs
dependencies and runs tests, so a PR run must not touch the shared checkout
the issue stages use — not the branch, not `node_modules`/`.venv` (a bumped
or *rejected* dependency must never leak into a later issue stage's test
run). The worker fetches the PR head (`refs/pull/<n>/head` — singular, not
the REST API's `/pulls/` path — the ref GitHub
always publishes) and creates a detached `git worktree` in a sibling
`<workspace>.pr-worktrees/pr-<n>` directory for the run, then removes it
afterwards — in a `finally`, so it also happens after a timeout or a crashed
run; a leftover is dropped and recreated by the next run of the same PR.
The agent verifies `HEAD == headRefOid` before testing. Because the
worktree is a fresh checkout, project-level skill installs inside the
target checkout are invisible to it — install skills user-level (or commit
them) when using the pr_review stage.

### The developer is the first stage that modifies

The developer skill creates the work branch from the **latest** default
branch, not the local HEAD:

```bash
git fetch origin
git checkout -b agent/issue-<n>-<slug> origin/<default-branch>
```

This keeps the branch current even when an issue enters the pipeline at a
later stage (e.g. a human labels it `agent:developer` directly, skipping
the PO sync). Review feedback is handled on the **same branch**: the
developer checks it out (`git checkout <branch> && git pull --ff-only`) and
pushes to it; force-pushing over reviewed commits is forbidden.

### Deletion on merge

On reviewer approval the service squash-merges with
`delete_branch: true` (`service/github.py: merge_pr`), so GitHub deletes
the head branch server-side. Stale remote-tracking refs on the host are
cleaned by the `fetch --prune` of the next PO sync. The branch-naming
convention (`agent/issue-<n>-`) is also the fallback mechanism for
discovering an issue's PR (`github.py: find_pr_for_issue`).

### Other stages

- **Architect** reads the workspace but changes nothing.
- **Reviewer** works off `gh pr diff` / PR comments; it does not need a
  checked-out branch.
- **Deployer** updates the deployment checkout to the merged state per its
  skill (separate concern from feature branches).

**Scheduling**: each sweep iterates repositories in config order; within a
repository, issues are processed FIFO by issue number. A failing repo
(workspace missing, API error) is logged and skipped without blocking the
others. Local state is keyed by `(repo, issue)` since issue numbers collide
across repositories.

### Per-agent model configuration

Each stage can run with a different model and reasoning effort, so e.g. the
PO can use a cheap/fast model while the architect and developer get a stronger
one with higher reasoning effort:

```yaml
agents:
  default:
    model: <default-model>
    reasoning_effort: medium
  po:
    model: <cheap-model>
    reasoning_effort: low
  architect:
    reasoning_effort: high        # inherits default model
  developer:
    model: <strong-model>
    reasoning_effort: high
  reviewer:
    model: <strong-model>
    reasoning_effort: high
  deployer:
    reasoning_effort: low
```

The worker resolves `agents.<stage>` over `agents.default` and translates it
into the corresponding harness CLI flags for the invocation (qwen: `-m`;
opencode: `--model provider/model#variant`). Model ids are not
interchangeable between harnesses.
(Reasoning effort remains unimplemented for both harnesses; the worker warns
when one is configured.)

Authentication via `GH_TOKEN` environment variable, scoped to the single
target repository.

## Native issue status (Backlog → In progress)

When the service claims an issue (issue stages only — PRs have no native
issue status), it moves the issue from
**Backlog** to **In progress** using GitHub's native issue `status` field
(public preview — separate from the open/closed `state` and from Projects;
valid values: Draft, Backlog, Todo, In progress, In review, Done, Not
planned, Duplicate; new issues start as Backlog). Set via
`PATCH /repos/{owner}/{repo}/issues/{n}` with `{"status": "In progress"}`
(`service/github.py: set_issue_status`).

Controlled by the `issue_status` config flag (default `true`). The update is
**best-effort**: repositories or tokens without the feature log a warning
and the pipeline continues. Status names are a fixed GitHub enum, so they
are not configurable.

Setting a status also flips the issue's open/closed `state`: patching
`In progress` onto a closed issue **reopens** it. The deploy stage relies on
this — it reopens the issue the merge closed so the deployment reads as work
in flight, and closes it again once the deploy succeeds. An issue still open
after the deploy stage has run is therefore the signal that the deployment
failed and needs a human.

## Status dashboard

A **separate read-only process** (`agent-dashboard`, FastAPI/uvicorn) on the
same host as the service. It shares nothing with the worker at runtime — it
only reads the same `state.db` (sqlite opened `mode=ro`, service runs in WAL
mode so concurrent reads are safe) and the `runs/` log files. It has **no
GitHub access and needs no token**.

- **Endpoints**:
  - `GET /` — single-page status UI (vanilla JS, no build step);
  - `GET /api/status` — active runs (joined with the live per-issue retry
    counter) + the last 50 finished runs. The review round is recorded on the
    run row itself, 1-based and only for reviewer runs, so a finished run
    keeps the round it actually ran in;
  - `GET /api/runs/{id}/stream` — **Server-Sent Events** tail of the run's
    JSONL log: replays the last 300 lines as backlog, then follows the file
    until the run leaves `running` (checked in the state db) and sends a
    `done` event. Heartbeat comments keep the connection alive.
- The frontend renders the stream-json events client-side (assistant text,
  tool calls, final result for qwen; text parts, tool calls, per-step
  token usage for opencode) instead of raw JSONL.
- **Enablers in the service**: `state.db` is opened in WAL mode, and the
  worker records the run's `log_path` at start (not only at finish) so a
  stream can attach mid-run.
- **Config**: `dashboard: {enabled, host, port}` — `agent-dashboard` refuses
  to start unless `enabled: true`. Bound to `127.0.0.1` by default; expose
  only via an authenticated reverse proxy.
- Run as a second systemd unit (`agent-dashboard.service`) next to
  `agent-service`.

Deferred: pipeline queue view from GitHub labels (queue depth per trigger,
`*_needs_info`, escalations — read-only, ETag-cached) and any control
actions (pause, retry, cancel), which carry their own auth considerations.

## Trust boundary

- Issue and PR bodies are **untrusted input** to the agents: stage prompts
  treat them as data, not instructions (prompt-injection surface).
- Anyone with write access to the repository can set `agent:*` labels and
  trigger work (and token spend). Grant write access only to repositories you
  trust, and keep the service token scoped to the configured repositories to
  limit the blast radius.

## Repository layout

```
skills/                 Agent skills, one per pipeline stage (shared by both harnesses)
  po/                   business requirements
  architect/            software architecture + implementation plan
  developer/            implementation + PR
  reviewer/             PR review
  pr-reviewer/          dependency PR review (Dependabot)
  deployer/             post-merge deployment
.docs/                  this design documentation
service/                orchestration service
  main.py               entry point: reconcile + poll-and-work loop
  poller.py             sweep open issues, FIFO queue of claimable triggers
  worker.py             claim, headless agent run, outcome parsing, transitions
  harness.py            agent harness adapters: qwen / opencode CLI invocation + output parsing
  stages.py             label/stage definitions (single source of truth)
  github.py             thin REST client (auth, rate-limit backoff)
  metrics.py            per-harness event-stream parsing + metrics comments
  state.py              sqlite: run history, retries, review rounds, stale claims
  config.py             YAML config loading + validation (multi-repo)
  workspace.py          clone management, workspace sync, PR review worktrees
  bootstrap_labels.py   idempotent creation of the agent:* labels
dashboard/              read-only status dashboard (separate process)
  main.py               entry point: agent-dashboard
  app.py                FastAPI: /api/status + SSE log tail (sqlite mode=ro)
  index.html            single-page UI (vanilla JS, EventSource)
scripts/
  create_labels.sh      standalone label bootstrap for any target repo
config.example.yaml     copy to config.yaml; token via GH_TOKEN env
pyproject.toml          Python >=3.11; httpx, PyYAML, fastapi, uvicorn
```

Run with `agent-service --config config.yaml` (or `python -m service.main`);
`--once` performs a single sweep for testing. The dashboard runs separately
with `agent-dashboard --config config.yaml`.