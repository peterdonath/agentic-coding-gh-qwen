"""Workspace resolution: service-managed clones and best-effort sync."""

from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

from .config import RepoConfig

log = logging.getLogger(__name__)


def _git(args: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def ensure_workspace(repo: RepoConfig, clone_root: str) -> Path:
    """Return the repo's checkout directory, cloning it if configured to.

    Raises RuntimeError when the workspace cannot be made available; callers
    skip the repo for this sweep and retry on the next one.
    """
    if repo.clone:
        path = Path(clone_root) / repo.slug
        if (path / ".git").exists():
            return path
        if path.exists() and any(path.iterdir()):
            raise RuntimeError(f"workspace {path} exists but is not a git checkout")
        path.parent.mkdir(parents=True, exist_ok=True)
        log.info("cloning %s into %s", repo.clone_url, path)
        rc, _out, err = _git(["clone", repo.clone_url, str(path)])
        if rc != 0:
            raise RuntimeError(f"git clone failed for {repo.repo}: {err[:300]}")
        return path

    path = Path(repo.workspace or "")
    if not path.is_dir():
        raise RuntimeError(f"workspace {path} does not exist")
    return path


def default_branch(path: Path) -> str | None:
    rc, out, _err = _git(
        ["-C", str(path), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"]
    )
    if rc == 0 and out:
        return out.removeprefix("origin/")
    for candidate in ("main", "master"):
        rc, _out, _err = _git(["-C", str(path), "rev-parse", "--verify", f"origin/{candidate}"])
        if rc == 0:
            return candidate
    return None


def pr_worktrees_dir(workspace: Path) -> Path:
    """Dedicated sibling directory holding the per-PR review worktrees.

    Resolves `workspace` first: with a relative path (the default
    `clone_root: workspaces` is relative) the two interpretations of a
    relative worktree path split — `git worktree add <path>` resolves it
    against the workspace it runs in, while `mkdir`, `exists()` and
    `Popen(cwd=...)` resolve it against the service's cwd — so the
    worktree would land inside the workspace and the run would crash on a
    nonexistent cwd.
    """
    workspace = workspace.resolve()
    return workspace.parent / f"{workspace.name}.pr-worktrees"


def make_pr_worktree(workspace: Path, pr: int) -> Path:
    """Create a detached worktree at the PR head for an isolated PR run.

    The pr_review stage installs dependencies and runs tests in this
    throwaway checkout; it is removed afterwards (remove_pr_worktree), so
    neither branch state nor installed versions (node_modules/.venv/...)
    leak into the shared workspace the issue stages use. Raises
    RuntimeError when the worktree cannot be created — callers take the
    bounded retry path.
    """
    path = pr_worktrees_dir(workspace) / f"pr-{pr}"
    # A leftover from a crashed run must not block (or collide with) this
    # one: drop it first, then clean dangling registrations.
    if path.exists():
        _git(["-C", str(workspace), "worktree", "remove", "--force", str(path)])
        shutil.rmtree(path, ignore_errors=True)
    _git(["-C", str(workspace), "worktree", "prune"])
    pr_worktrees_dir(workspace).mkdir(parents=True, exist_ok=True)
    # The head commit may not exist locally: fetch the PR head ref GitHub
    # always publishes (the same commit as the API's headRefOid). The git
    # ref is refs/pull/<n>/head — SINGULAR; /pulls/ (plural) is the REST
    # API path, not a git ref, and fetching it fails with "couldn't find
    # remote ref".
    rc, _out, err = _git(
        ["-C", str(workspace), "fetch", "--quiet", "origin", f"refs/pull/{pr}/head"]
    )
    if rc != 0:
        raise RuntimeError(f"could not fetch the head of PR #{pr}: {err[:300]}")
    rc, _out, err = _git(
        ["-C", str(workspace), "worktree", "add", "--detach", str(path), "FETCH_HEAD"]
    )
    if rc != 0:
        raise RuntimeError(f"could not create the worktree for PR #{pr}: {err[:300]}")
    return path


def remove_pr_worktree(workspace: Path, pr: int) -> None:
    """Best-effort: remove a PR's worktree, installs and all. Never raises.

    Called after every PR run — including after timeouts and crashed runs
    (the worker calls it from a finally). A leftover is harmless: the next
    run for the same PR drops it before creating a new one.
    """
    path = pr_worktrees_dir(workspace) / f"pr-{pr}"
    if not path.exists():
        return
    rc, _out, err = _git(["-C", str(workspace), "worktree", "remove", "--force", str(path)])
    if rc != 0:
        log.warning("could not remove the PR worktree %s: %s", path, err[:200])
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    _git(["-C", str(workspace), "worktree", "prune"])


def sync_workspace(path: Path) -> None:
    """Best-effort: fetch and fast-forward the default branch. Never raises.

    Only ever fast-forwards and never resets, so unpushed agent work from an
    interrupted run is not destroyed; conflicts are surfaced as warnings.
    """
    branch = default_branch(path)
    if not branch:
        log.warning("cannot determine default branch for %s; skipping sync", path)
        return
    for args in (
        ["fetch", "--prune", "origin"],
        ["checkout", branch],
        ["pull", "--ff-only"],
    ):
        rc, _out, err = _git(["-C", str(path), *args])
        if rc != 0:
            log.warning("git %s failed in %s: %s", " ".join(args), path, err[:200])
            return