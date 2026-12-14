"""Entry point: startup reconciliation, then the poll-and-work loop."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import time

from . import stages
from .config import Config, RepoConfig, load
from .github import GitHub
from .poller import sweep
from .projects import ProjectBoard
from .state import State
from .worker import Worker
from .workspace import ensure_workspace

log = logging.getLogger("service")

# How many times a stale in_progress claim may be re-queued before escalation.
MAX_STALE_CLAIMS = 3

shutdown = False


def _handle_signal(signum, _frame) -> None:
    global shutdown
    shutdown = True
    log.info("received signal %s; shutting down after current run", signum)


def reconcile(gh: GitHub, state: State, repo_cfg: RepoConfig) -> None:
    """Recover issues left in *_in_progress by a previous crash."""
    for stage, in_progress in stages.IN_PROGRESS.items():
        for issue in gh.list_issues_by_label(in_progress):
            if "pull_request" in issue:
                continue
            number = issue["number"]
            st = state.issue_state(repo_cfg.repo, number)
            st.stale_claims += 1
            if st.stale_claims > MAX_STALE_CLAIMS:
                log.error("%s#%s: stale claim %s times; escalating",
                          repo_cfg.repo, number, st.stale_claims)
                state.save_issue_state(st)
                gh.post_comment(
                    number,
                    "## Agent pipeline — human review needed\n\n"
                    f"Stage `{stage}` kept getting stuck in `{in_progress}` "
                    "(likely repeated crashes). Escalating to a human.",
                )
                gh.remove_label(number, in_progress)
                gh.add_label(number, stages.HUMAN_REVIEW)
                continue
            log.warning("%s#%s: stale %s claim; re-queuing (%s/%s)",
                        repo_cfg.repo, number, stage, st.stale_claims, MAX_STALE_CLAIMS)
            gh.remove_label(number, in_progress)
            gh.add_label(number, stages.STAGE_TO_TRIGGER[stage])
            state.save_issue_state(st)


def process_repo(
    repo_cfg: RepoConfig, gh: GitHub, state: State, cfg: Config, board: ProjectBoard | None = None
) -> None:
    """One sweep + work pass for a single repository. Never raises."""
    try:
        workspace = ensure_workspace(repo_cfg, cfg.clone_root)
    except RuntimeError as exc:
        log.error("repo %s: workspace unavailable: %s", repo_cfg.repo, exc)
        return

    try:
        queue = sweep(gh)
    except RuntimeError as exc:
        log.error("repo %s: sweep failed: %s", repo_cfg.repo, exc)
        return

    for issue, stage in queue:
        if shutdown:
            return
        worker = Worker(cfg, gh, state, repo_cfg, workspace, board=board)
        try:
            worker.process(issue, stage)
        except RuntimeError as exc:
            log.error("%s#%s: stage %s errored: %s", repo_cfg.repo, issue, stage, exc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agentic pipeline orchestration service")
    parser.add_argument("--config", default="config.yaml", help="path to config YAML")
    parser.add_argument("--once", action="store_true", help="run a single sweep and exit")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        cfg = load(args.config)
    except (OSError, ValueError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    state = State(cfg.state_db)
    killed = state.kill_orphaned_runs()
    if killed:
        log.info("marked %s orphaned run(s) as killed", killed)

    clients = {rc.repo: GitHub(cfg.token, rc.repo) for rc in cfg.repositories}
    # One board instance for all repos: the GraphQL client is token-scoped,
    # not repo-scoped, and item IDs are cached per (repo, issue).
    board = (
        ProjectBoard(next(iter(clients.values())).client, cfg.project)
        if cfg.project and clients
        else None
    )

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        for rc in cfg.repositories:
            try:
                reconcile(clients[rc.repo], state, rc)
            except RuntimeError as exc:
                log.error("repo %s: reconcile failed: %s", rc.repo, exc)

        while not shutdown:
            for rc in cfg.repositories:
                if shutdown:
                    break
                process_repo(rc, clients[rc.repo], state, cfg, board)
            if args.once:
                break
            # Sleep in short increments so signals are honored promptly.
            deadline = time.monotonic() + cfg.poll_interval_seconds
            while not shutdown and time.monotonic() < deadline:
                time.sleep(1)
    finally:
        for gh in clients.values():
            gh.close()
        state.close()
        log.info("shutdown complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())