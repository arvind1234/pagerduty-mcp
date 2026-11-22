"""PagerDuty REST API client.

Everything about talking to PagerDuty lives here, so the tools never deal with HTTP:
authentication, one request at a time, retries for rate limits (429) and server errors,
and the wait budget that stops a tool call from hanging.
"""

from __future__ import annotations

import math
import random
import threading
import time
from typing import Callable

import httpx

from pd_mcp.config import Settings

Params = "list[tuple[str, str | int]] | None"

RETRYABLE_SERVER_STATUSES = {500, 502, 503, 504}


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
        detail = response.json().get("error", {}).get("message", "")
    except ValueError:
        detail = ""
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
        self.blocked_until = 0.0  # shared cooldown after a 429 with ratelimit-reset
        self._http = httpx.Client(
            base_url=settings.base_url,
            timeout=settings.request_timeout_seconds,
            transport=transport,
            headers={
                "Authorization": f"Token token={settings.api_token}",
                "Accept": "application/vnd.pagerduty+json;version=2",
            },
        )

    def get(self, path: str, params: Params = None) -> dict:
        """GET a PagerDuty endpoint, retrying 429s and server errors within the wait budget."""
        budget = self.settings.wait_budget_seconds
        attempt = 0
        while True:
            try:
                with self._lock:
                    response = self._http.get(path, params=params)
            except (httpx.TimeoutException, httpx.TransportError):
                response = None

            if response is not None and response.is_success:
                return response.json()

            wait, final_error = self._plan_retry(response, attempt)
            if attempt >= self.settings.max_retries or wait > budget:
                raise final_error(wait)
            self._sleep(wait)
            budget -= wait
            attempt += 1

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
            return self._rand(0, s.rate_limit_fallback_base_seconds * 2**attempt), rate_limited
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
