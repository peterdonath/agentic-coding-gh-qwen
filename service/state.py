"""Durable service state in sqlite: run history and per-issue counters."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue INTEGER NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    pr_number INTEGER,
    log_path TEXT,
    started_at REAL NOT NULL,
    finished_at REAL
);
CREATE TABLE IF NOT EXISTS issue_state (
    issue INTEGER PRIMARY KEY,
    review_round INTEGER NOT NULL DEFAULT 0,
    retries INTEGER NOT NULL DEFAULT 0,
    stale_claims INTEGER NOT NULL DEFAULT 0,
    pr_number INTEGER,
    updated_at REAL
);
"""

TERMINAL_RUN_STATUSES = ("done", "failed", "killed")


@dataclass
class IssueState:
    issue: int
    review_round: int = 0
    retries: int = 0
    stale_claims: int = 0
    pr_number: int | None = None


class State:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # -- per-issue counters ------------------------------------------

    def issue_state(self, issue: int) -> IssueState:
        row = self.db.execute(
            "SELECT * FROM issue_state WHERE issue = ?", (issue,)
        ).fetchone()
        if row is None:
            return IssueState(issue=issue)
        return IssueState(
            issue=row["issue"],
            review_round=row["review_round"],
            retries=row["retries"],
            stale_claims=row["stale_claims"],
            pr_number=row["pr_number"],
        )

    def save_issue_state(self, st: IssueState) -> None:
        self.db.execute(
            """INSERT INTO issue_state (issue, review_round, retries, stale_claims, pr_number, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(issue) DO UPDATE SET
                 review_round = excluded.review_round,
                 retries = excluded.retries,
                 stale_claims = excluded.stale_claims,
                 pr_number = excluded.pr_number,
                 updated_at = excluded.updated_at""",
            (st.issue, st.review_round, st.retries, st.stale_claims, st.pr_number, time.time()),
        )
        self.db.commit()

    # -- runs ----------------------------------------------------------

    def start_run(self, issue: int, stage: str) -> int:
        cur = self.db.execute(
            "INSERT INTO runs (issue, stage, started_at) VALUES (?, ?, ?)",
            (issue, stage, time.time()),
        )
        self.db.commit()
        return cur.lastrowid

    def finish_run(
        self, run_id: int, status: str, *, pr_number: int | None = None, log_path: str | None = None
    ) -> None:
        self.db.execute(
            "UPDATE runs SET status = ?, pr_number = ?, log_path = ?, finished_at = ? WHERE id = ?",
            (status, pr_number, log_path, time.time(), run_id),
        )
        self.db.commit()

    def has_running_run(self, issue: int) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM runs WHERE issue = ? AND status = 'running' LIMIT 1", (issue,)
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