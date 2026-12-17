"""FastAPI app: run status + SSE live tail of agent output.

Reads the same state.db and runs/ logs as agent-service, but strictly
read-only (sqlite ``mode=ro``) — the dashboard can never write pipeline
state. No GitHub access.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse

from service.config import Config

INDEX_HTML = Path(__file__).with_name("index.html")

BACKLOG_LINES = 300      # lines replayed when a stream attaches
POLL_SECONDS = 0.5       # log-file poll interval while following
HEARTBEAT_LOOPS = 10     # ~5 s between SSE keep-alive comments
WAIT_FOR_FILE_SECONDS = 30


def _connect_ro(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect(f"{Path(db_path).absolute().as_uri()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _run_row(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "repo": row["repo"],
        "issue": row["issue"],
        "stage": row["stage"],
        "status": row["status"],
        "pr_number": row["pr_number"],
        "review_round": row["review_round"],
        "log_path": row["log_path"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }


def _sse(payload: str) -> str:
    # SSE data fields cannot contain raw newlines.
    return f"data: {payload.rstrip(chr(10)).rstrip(chr(13))}\n\n"


def _tail(path: Path, db_path: str, run_id: int):
    """Yield SSE frames for a run's log.

    Finished runs: the whole file, then a done event. Running runs: the last
    BACKLOG_LINES lines, then live lines until the run ends.
    """
    yield ": agent run log tail\n\n"

    deadline = time.monotonic() + WAIT_FOR_FILE_SECONDS
    while not path.exists():
        if time.monotonic() > deadline:
            yield f"event: error\ndata: log file never appeared: {path}\n\n"
            return
        time.sleep(POLL_SECONDS)
        yield ": ping\n\n"

    con = _connect_ro(db_path)
    row = con.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()
    status = row["status"] if row is not None else "unknown"

    fh = path.open("r", errors="replace")
    try:
        if status != "running":
            for line in fh.readlines():
                yield _sse(line)
            yield "event: done\n" + _sse(json.dumps({"status": status}))
            return

        for line in fh.readlines()[-BACKLOG_LINES:]:
            yield _sse(line)

        idle = 0
        while True:
            chunk = fh.read()
            if chunk:
                for line in chunk.splitlines(keepends=True):
                    yield _sse(line)
                idle = 0
                continue
            row = con.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None or row["status"] != "running":
                final = row["status"] if row else "unknown"
                yield "event: done\n" + _sse(json.dumps({"status": final}))
                return
            time.sleep(POLL_SECONDS)
            idle += 1
            if idle % HEARTBEAT_LOOPS == 0:
                yield ": ping\n\n"
    finally:
        fh.close()
        con.close()


def create_app(cfg: Config) -> FastAPI:
    app = FastAPI(title="agent pipeline dashboard", docs_url=None, redoc_url=None)
    db_path = cfg.state_db

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return INDEX_HTML.read_text()

    @app.get("/api/status")
    def status() -> dict:
        try:
            con = _connect_ro(db_path)
        except sqlite3.Error as exc:
            return {"error": f"state db unavailable: {exc}", "active": [], "recent": []}
        try:
            active = []
            for row in con.execute(
                "SELECT * FROM runs WHERE status = 'running' ORDER BY started_at"
            ):
                run = _run_row(row)
                # Retries are a live per-issue counter; the review round is
                # the one recorded on the run itself (see _run_row).
                counter = con.execute(
                    "SELECT retries FROM issue_state WHERE repo = ? AND issue = ?",
                    (run["repo"], run["issue"]),
                ).fetchone()
                if counter is not None:
                    run["retries"] = counter["retries"]
                active.append(run)
            recent = [
                _run_row(row)
                for row in con.execute(
                    "SELECT * FROM runs WHERE status != 'running' "
                    "ORDER BY COALESCE(finished_at, started_at) DESC LIMIT 50"
                )
            ]
        finally:
            con.close()
        return {"active": active, "recent": recent, "generated_at": time.time()}

    @app.get("/api/runs/{run_id}/stream")
    def stream(run_id: int) -> StreamingResponse:
        try:
            con = _connect_ro(db_path)
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=f"state db unavailable: {exc}")
        try:
            row = con.execute("SELECT log_path FROM runs WHERE id = ?", (run_id,)).fetchone()
        finally:
            con.close()
        if row is None:
            raise HTTPException(status_code=404, detail=f"run {run_id} not found")
        if not row["log_path"]:
            raise HTTPException(status_code=409, detail=f"run {run_id} has no log file")
        return StreamingResponse(
            _tail(Path(row["log_path"]), db_path, run_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    return app