"""Workspace resolution: service-managed clones and best-effort sync."""

from __future__ import annotations

import logging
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