"""Thin GitHub REST client: PAT auth, rate-limit backoff, label/comment ops."""

from __future__ import annotations

import logging
import time
import urllib.parse

import httpx

log = logging.getLogger(__name__)

API = "https://api.github.com"


class RateLimitExceeded(Exception):
    pass


class GitHub:
    def __init__(self, token: str, repo: str):
        self.repo = repo
        self.client = httpx.Client(
            base_url=API,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=30.0,
        )

    def close(self) -> None:
        self.client.close()

    # -- low level ---------------------------------------------------

    def _request(self, method: str, url: str, *, params=None, **kwargs) -> httpx.Response:
        for _ in range(6):
            resp = self.client.request(method, url, params=params, **kwargs)
            if resp.status_code in (403, 429):
                delay = self._retry_delay(resp)
                log.warning("rate limited on %s %s; sleeping %.0fs", method, url, delay)
                time.sleep(delay)
                continue
            if resp.status_code >= 400:
                raise RuntimeError(
                    f"GitHub API {method} {url} -> {resp.status_code}: {resp.text[:300]}"
                )
            return resp
        raise RateLimitExceeded(f"giving up on {method} {url} after repeated 403/429")

    @staticmethod
    def _retry_delay(resp: httpx.Response) -> float:
        if "Retry-After" in resp.headers:
            return min(float(resp.headers["Retry-After"]), 300.0)
        reset = resp.headers.get("X-RateLimit-Reset")
        if reset:
            return max(0.0, min(float(reset) - time.time() + 5.0, 300.0))
        return 60.0

    # -- issues --------------------------------------------------------

    def _repo_url(self, suffix: str = "") -> str:
        return f"/repos/{self.repo}{suffix}"

    def list_open_issues(self) -> list[dict]:
        issues: list[dict] = []
        page = 1
        while True:
            resp = self._request(
                "GET",
                self._repo_url("/issues"),
                params={"state": "open", "per_page": 100, "page": page},
            )
            batch = resp.json()
            issues.extend(batch)
            if len(batch) < 100:
                return issues
            page += 1

    def list_issues_by_label(self, label: str, state: str = "open") -> list[dict]:
        resp = self._request(
            "GET",
            self._repo_url("/issues"),
            params={"state": state, "labels": label, "per_page": 100},
        )
        return resp.json()

    def get_issue(self, number: int) -> dict:
        resp = self._request("GET", self._repo_url(f"/issues/{number}"))
        return resp.json()

    def add_label(self, issue: int, label: str) -> None:
        self._request("POST", self._repo_url(f"/issues/{issue}/labels"), json={"labels": [label]})

    def remove_label(self, issue: int, label: str) -> bool:
        """Returns False if the label was not present (404)."""
        quoted = urllib.parse.quote(label, safe="")
        resp = self.client.request(
            "DELETE", self._repo_url(f"/issues/{issue}/labels/{quoted}")
        )
        if resp.status_code == 404:
            return False
        if resp.status_code >= 400:
            raise RuntimeError(f"remove label failed: {resp.status_code}: {resp.text[:200]}")
        return True

    def post_comment(self, issue: int, body: str) -> None:
        self._request("POST", self._repo_url(f"/issues/{issue}/comments"), json={"body": body})

    def set_issue_status(self, issue: int, status: str) -> None:
        """Set the native issue status (public preview): Draft, Backlog, Todo,
        In progress, In review, Done, Not planned, Duplicate. New issues
        start as Backlog. Raises RuntimeError when the repository lacks the
        feature or the token lacks permission — callers treat it as
        best-effort."""
        self._request(
            "PATCH", self._repo_url(f"/issues/{issue}"), json={"status": status}
        )

    def close_issue(self, issue: int) -> None:
        """Idempotent: a squash-merged PR with 'Closes #N' auto-closes the
        issue, and a blind PATCH then fails with 422."""
        current = self.get_issue(issue)
        if current.get("state") == "closed":
            log.info("issue #%s already closed; skipping close", issue)
            return
        self._request("PATCH", self._repo_url(f"/issues/{issue}"), json={"state": "closed"})

    def reopen_issue(self, issue: int) -> None:
        """Idempotent: PATCHing an open issue back to open changes nothing."""
        self._request("PATCH", self._repo_url(f"/issues/{issue}"), json={"state": "open"})

    # -- pull requests ---------------------------------------------------

    def list_open_prs(self) -> list[dict]:
        resp = self._request(
            "GET", self._repo_url("/pulls"), params={"state": "open", "per_page": 100}
        )
        return resp.json()

    def find_pr_for_issue(self, issue: int) -> int | None:
        """Find the PR whose body closes the issue, or whose head branch matches."""
        prefix = f"agent/issue-{issue}-"
        for pr in self.list_open_prs():
            body = pr.get("body") or ""
            if f"#{issue}" in body and any(
                kw in body for kw in ("Closes", "closes", "Fixes", "fixes", "Resolves", "resolves")
            ):
                return pr["number"]
            if (pr.get("head") or {}).get("ref", "").startswith(prefix):
                return pr["number"]
        return None

    def merge_pr(self, pr: int) -> None:
        self._request(
            "PUT",
            self._repo_url(f"/pulls/{pr}/merge"),
            json={"merge_method": "squash", "delete_branch": True},
        )