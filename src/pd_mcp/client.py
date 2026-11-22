"""PagerDuty REST API client.

Everything about talking to PagerDuty lives here, so the tools never deal with HTTP:
authentication, one request at a time, retries for rate limits (429) and server errors,
and the wait budget that stops a tool call from hanging.
"""

from __future__ import annotations

import contextvars
import math
import random
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator

import httpx

from pd_mcp.config import Settings

Params = "list[tuple[str, str | int]] | None"

RETRYABLE_SERVER_STATUSES = {500, 502, 503, 504}

# Remaining wait budget for the current tool call, shared by every request it makes.
# Holds a one-element list so nested get() calls can deduct from the same budget.
_budget: contextvars.ContextVar[list[float] | None] = contextvars.ContextVar("pd_budget", default=None)


class PagerDutyError(Exception):
    """A failure the tools report back to the model as a structured result."""

    def __init__(self, code: str, message: str, retry_after_seconds: float | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after_seconds = retry_after_seconds

    def to_dict(self) -> dict:
        result = {"error": self.code, "message": self.message}
        if self.retry_after_seconds is not None:
            result["retry_after_seconds"] = math.ceil(self.retry_after_seconds)
        return result


def rate_limited(wait: float) -> PagerDutyError:
    seconds = math.ceil(wait)
    return PagerDutyError(
        "rate_limited",
        f"PagerDuty rate limit reached. Do not retry before {seconds}s. "
        "Tell the user on-call/incident data is temporarily unavailable.",
        wait,
    )


def _non_retryable(response: httpx.Response) -> PagerDutyError:
    status = response.status_code
    try:
        body = response.json()
    except ValueError:
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    detail = error.get("message", "") if isinstance(error, dict) else (error if isinstance(error, str) else "")
    suffix = f": {detail}" if detail else ""
    if status in (401, 403):
        return PagerDutyError("auth_failed", f"PagerDuty rejected the API token ({status}){suffix}")
    if status == 404:
        return PagerDutyError("not_found", f"PagerDuty returned 404 Not Found{suffix}")
    return PagerDutyError("bad_request", f"PagerDuty rejected the request ({status}){suffix}")


def _header_seconds(response: httpx.Response, name: str) -> float | None:
    value = response.headers.get(name)
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


class PagerDutyClient:
    def __init__(
        self,
        settings: Settings,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        rand: Callable[[float, float], float] = random.uniform,
    ):
        self.settings = settings
        self._sleep = sleep
        self._clock = clock
        self._rand = rand
        self._lock = threading.Lock()  # one in-flight request per process
        self.blocked_until = 0.0  # shared cooldown after a 429; only written under the lock
        self._http = httpx.Client(
            base_url=settings.base_url,
            timeout=settings.request_timeout_seconds,
            transport=transport,
            headers={
                "Authorization": f"Token token={settings.api_token}",
                "Accept": "application/vnd.pagerduty+json;version=2",
            },
        )

    @contextmanager
    def deadline(self, seconds: float | None = None) -> Iterator[None]:
        """Share one wait budget across every request made inside the block (one tool call)."""
        token = _budget.set([self.settings.wait_budget_seconds if seconds is None else seconds])
        try:
            yield
        finally:
            _budget.reset(token)

    def get(self, path: str, params: Params = None) -> dict:
        """GET a PagerDuty endpoint, retrying 429s and server errors within the wait budget."""
        budget = _budget.get() or [self.settings.wait_budget_seconds]
        attempt = 0
        while True:
            self._wait_for_cooldown(budget)
            with self._lock:
                # Re-check under the lock: a request that was queued behind one that just
                # got a 429 must not be sent. Loop back so the cooldown check waits or fails.
                if self.blocked_until > self._clock():
                    continue
                try:
                    response = self._http.get(path, params=params)
                except (httpx.TimeoutException, httpx.TransportError):
                    response = None
                if response is None or not response.is_success:
                    # Decided under the lock so a 429's cooldown is visible before anyone else sends.
                    wait, final_error = self._plan_retry(response, attempt)

            if response is not None and response.is_success:
                self._throttle(response, budget)
                try:
                    return response.json()
                except ValueError:
                    raise PagerDutyError(
                        "upstream_unavailable",
                        "PagerDuty returned a response that is not JSON (a proxy or captive portal "
                        "may be in the way). Tell the user the data is temporarily unavailable.") from None

            if attempt >= self.settings.max_retries or wait > budget[0]:
                raise final_error(wait)
            self._sleep(wait)
            budget[0] -= wait
            attempt += 1

    def paginate(self, path: str, key: str, params: Params = None,
                 max_items: int = 1000) -> tuple[list[dict], bool]:
        """Collect a list endpoint page by page (limit=100). Returns (items, truncated).

        Each page goes through get(), so a 429 on page 3 retries page 3 only. If a page
        finally fails the error propagates: we never return a partial list as if complete.
        """
        items: list[dict] = []
        offset = 0
        while True:
            page = self.get(path, list(params or []) + [("limit", 100), ("offset", offset)])
            items.extend(page.get(key, []))
            more = bool(page.get("more"))
            if len(items) >= max_items:
                return items[:max_items], more or len(items) > max_items
            if not more:
                return items, False
            offset += 100

    def _wait_for_cooldown(self, budget: list[float]) -> None:
        """If an earlier 429 told us to back off, wait it out or fail without sending a request."""
        needed = self.blocked_until - self._clock()
        if needed <= 0:
            return
        if needed > budget[0]:
            raise rate_limited(needed)
        self._sleep(needed)
        budget[0] -= needed

    def _throttle(self, response: httpx.Response, budget: list[float]) -> None:
        """Slow down a little when PagerDuty says we are close to the limit."""
        remaining = _header_seconds(response, "ratelimit-remaining")
        reset = _header_seconds(response, "ratelimit-reset")
        if remaining is None or reset is None or remaining >= self.settings.throttle_remaining_threshold:
            return
        pause = min(1.0, reset / max(remaining, 1), budget[0])
        if pause > 0:
            self._sleep(pause)
            budget[0] -= pause

    def _plan_retry(self, response: httpx.Response | None, attempt: int):
        """Return (seconds to wait, error factory if we give up). Raises for non-retryable errors."""
        s = self.settings
        if response is None:  # timeout or connection error
            return self._rand(0, s.server_error_base_seconds * 2**attempt), _unavailable
        status = response.status_code
        if status == 429:
            reset = _header_seconds(response, "ratelimit-reset")
            if reset is not None:
                self.blocked_until = max(self.blocked_until, self._clock() + reset)
                return reset + self._rand(0, 0.5), rate_limited
            wait = self._rand(0, s.rate_limit_fallback_base_seconds * 2**attempt)
            self.blocked_until = max(self.blocked_until, self._clock() + wait)
            return wait, rate_limited
        if status in RETRYABLE_SERVER_STATUSES:
            retry_after = _header_seconds(response, "Retry-After") if status == 503 else None
            if retry_after is not None:
                return retry_after, _unavailable
            return self._rand(0, s.server_error_base_seconds * 2**attempt), _unavailable
        raise _non_retryable(response)


def _unavailable(wait: float) -> PagerDutyError:
    return PagerDutyError(
        "upstream_unavailable",
        "PagerDuty is not responding right now (server errors or timeouts). "
        "Tell the user the data is temporarily unavailable.",
        wait,
    )
