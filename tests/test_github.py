"""_request error-classification tests (PR #14 review round 2).

A 403 without rate-limit markers is a permission problem (e.g. a
fine-grained token missing Contents: write), not rate limiting: it must
raise immediately with the response text — naming the actual error —
instead of stalling the single worker for up to 6 x 300 s and ending in
"giving up after repeated 403/429". Round 3: secondary rate limits do not
always carry Retry-After — a body that names the limit is the marker to
fall back on (GitHub's docs: wait at least a minute without it).

Run from the repo root:  python -m unittest discover -v
"""

from __future__ import annotations

import unittest
from unittest import mock

import httpx

from service.github import GitHub, RateLimitExceeded


def _resp(status: int, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(
        status,
        headers=headers or {},
        json={"message": "Resource not accessible by integration"},
        request=httpx.Request("PUT", "https://api.github.com/repos/o/r/pulls/1/merge"),
    )


class TestRequestErrorClassification(unittest.TestCase):
    def _gh(self) -> GitHub:
        gh = GitHub("token", "o/r")
        self.addCleanup(gh.close)
        return gh

    def test_permission_403_raises_immediately(self):
        # No Retry-After and no X-RateLimit-Remaining: 0 — this is a
        # permission denial, not a rate limit.
        gh = self._gh()
        gh.client.request = mock.Mock(return_value=_resp(403))
        with mock.patch("service.github.time.sleep") as sleep:
            with self.assertRaises(RuntimeError) as ctx:
                gh._request("PUT", "/repos/o/r/pulls/1/merge")
        sleep.assert_not_called()
        self.assertIn("403", str(ctx.exception))
        self.assertIn("Resource not accessible", str(ctx.exception))

    def test_rate_limit_403_still_backs_off(self):
        # X-RateLimit-Remaining: 0 is the primary-rate-limit signature:
        # the bounded sleep-and-retry behavior must be unchanged.
        gh = self._gh()
        gh.client.request = mock.Mock(
            return_value=_resp(403, {"X-RateLimit-Remaining": "0"})
        )
        with mock.patch("service.github.time.sleep") as sleep:
            with self.assertRaises(RateLimitExceeded):
                gh._request("PUT", "/repos/o/r/pulls/1/merge")
        self.assertEqual(sleep.call_count, 6)

    def test_secondary_rate_limit_with_retry_after_backs_off(self):
        gh = self._gh()
        gh.client.request = mock.Mock(return_value=_resp(403, {"Retry-After": "1"}))
        with mock.patch("service.github.time.sleep") as sleep:
            with self.assertRaises(RateLimitExceeded):
                gh._request("GET", "/repos/o/r/issues")
        self.assertEqual(sleep.call_count, 6)

    def test_429_is_always_rate_limiting(self):
        gh = self._gh()
        gh.client.request = mock.Mock(return_value=_resp(429))
        with mock.patch("service.github.time.sleep") as sleep:
            with self.assertRaises(RateLimitExceeded):
                gh._request("GET", "/repos/o/r/issues")
        self.assertEqual(sleep.call_count, 6)

    def test_secondary_rate_limit_without_retry_after_backs_off(self):
        # Secondary limits do not always send Retry-After; GitHub's docs
        # say to wait at least a minute when it is absent. The message
        # names the limit itself — that is the marker to fall back on,
        # instead of failing every stage immediately.
        gh = self._gh()
        resp = httpx.Response(
            403,
            headers={},
            json={
                "message": "You have exceeded a secondary rate limit. "
                "Please wait a few minutes before trying again."
            },
            request=httpx.Request("GET", "https://api.github.com/repos/o/r/issues"),
        )
        gh.client.request = mock.Mock(return_value=resp)
        with mock.patch("service.github.time.sleep") as sleep:
            with self.assertRaises(RateLimitExceeded):
                gh._request("GET", "/repos/o/r/issues")
        self.assertEqual(sleep.call_count, 6)
        sleep.assert_called_with(60.0)  # "wait at least a minute"


if __name__ == "__main__":
    unittest.main()
