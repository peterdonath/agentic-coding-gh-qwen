"""Durable service state in sqlite: run history and per-issue counters.

Keyed by (repo, issue) — issue numbers are only unique within a repository.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    issue INTEGER NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    pr_number INTEGER,
    review_round INTEGER,
    log_path TEXT,
    started_at REAL NOT NULL,
    finished_at REAL
);
CREATE TABLE IF NOT EXISTS issue_state (
    repo TEXT NOT NULL,
    issue INTEGER NOT NULL,
    review_round INTEGER NOT NULL DEFAULT 0,
    retries INTEGER NOT NULL DEFAULT 0,
    stale_claims INTEGER NOT NULL DEFAULT 0,
    pr_number INTEGER,
    updated_at REAL,
    PRIMARY KEY (repo, issue)
);
"""


@dataclass
class IssueState:
    repo: str
    issue: int
    review_round: int = 0
    retries: int = 0
    stale_claims: int = 0
    pr_number: int | None = None


class State:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        # WAL lets the read-only dashboard read while the service writes.
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.row_factory = sqlite3.Row
        self._migrate()
        self.db.executescript(SCHEMA)
        self._add_missing_run_columns()
        self.db.commit()

    def _migrate(self) -> None:
        """Drop pre-multi-repo tables (they lack the repo column)."""
        row = self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='issue_state'"
        ).fetchone()
        if row is None:
            return
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(issue_state)")}
        if "repo" not in cols:
            log.warning("state.db predates multi-repo support; recreating tables")
            self.db.executescript("DROP TABLE IF EXISTS issue_state; DROP TABLE IF EXISTS runs;")

    def _add_missing_run_columns(self) -> None:
        """ALTER in columns added to SCHEMA after the runs table first shipped;
        CREATE TABLE IF NOT EXISTS never touches an existing table."""
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(runs)")}
        if "review_round" not in cols:
            log.info("adding runs.review_round column")
            self.db.execute("ALTER TABLE runs ADD COLUMN review_round INTEGER")

    def close(self) -> None:
        self.db.close()

    # -- per-issue counters ------------------------------------------

    def issue_state(self, repo: str, issue: int) -> IssueState:
        row = self.db.execute(
            "SELECT * FROM issue_state WHERE repo = ? AND issue = ?", (repo, issue)
        ).fetchone()
        if row is None:
            return IssueState(repo=repo, issue=issue)
        return IssueState(
            repo=row["repo"],
            issue=row["issue"],
            review_round=row["review_round"],
            retries=row["retries"],
            stale_claims=row["stale_claims"],
            pr_number=row["pr_number"],
        )

    def save_issue_state(self, st: IssueState) -> None:
        self.db.execute(
            """INSERT INTO issue_state (repo, issue, review_round, retries, stale_claims, pr_number, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(repo, issue) DO UPDATE SET
                 review_round = excluded.review_round,
                 retries = excluded.retries,
                 stale_claims = excluded.stale_claims,
                 pr_number = excluded.pr_number,
                 updated_at = excluded.updated_at""",
            (st.repo, st.issue, st.review_round, st.retries, st.stale_claims, st.pr_number, time.time()),
        )
        self.db.commit()

    # -- runs ----------------------------------------------------------

    def start_run(
        self, repo: str, issue: int, stage: str, *, review_round: int | None = None
    ) -> int:
        cur = self.db.execute(
            "INSERT INTO runs (repo, issue, stage, review_round, started_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (repo, issue, stage, review_round, time.time()),
        )
        self.db.commit()
        return cur.lastrowid

    def set_run_log_path(self, run_id: int, log_path: str) -> None:
        """Record the log file while the run is still live (dashboard tail)."""
        self.db.execute("UPDATE runs SET log_path = ? WHERE id = ?", (log_path, run_id))
        self.db.commit()

    def finish_run(
        self, run_id: int, status: str, *, pr_number: int | None = None, log_path: str | None = None
    ) -> None:
        self.db.execute(
            "UPDATE runs SET status = ?, pr_number = ?, log_path = ?, finished_at = ? WHERE id = ?",
            (status, pr_number, log_path, time.time(), run_id),
        )
        self.db.commit()

    def has_running_run(self, repo: str, issue: int) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM runs WHERE repo = ? AND issue = ? AND status = 'running' LIMIT 1",
            (repo, issue),
        ).fetchone()
        return row is not None

    def kill_orphaned_runs(self) -> int:
        """Mark runs left in 'running' by a previous crash as killed."""
        cur = self.db.execute(
            "UPDATE runs SET status = 'killed', finished_at = ? WHERE status = 'running'",
            (time.time(),),
        )
        self.db.commit()
        return cur.rowcount