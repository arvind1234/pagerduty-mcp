"""Test helpers: a fake PagerDuty API on httpx.MockTransport, plus a client with a fake clock."""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Callable

import httpx
import pytest

from pd_mcp.client import PagerDutyClient
from pd_mcp.config import Settings

Responder = "dict | httpx.Response | Exception | Callable[[httpx.Request], httpx.Response]"


class FakePD:
    """Routes requests by URL path to queued responses. The last queued response repeats."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self._routes: dict[str, list] = defaultdict(list)

    def add(self, path: str, *responses) -> None:
        self._routes[path].extend(responses)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        queue = self._routes.get(request.url.path)
        if not queue:
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        if callable(item) and not isinstance(item, httpx.Response):
            return item(request)
        if isinstance(item, httpx.Response):
            return item
        return httpx.Response(200, json=item)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)


def rl(status: int = 429, reset: int | None = None, remaining: int | None = None,
       body: dict | str | None = None, headers: dict | None = None) -> httpx.Response:
    """Build a response with PagerDuty's lowercase ratelimit-* headers when given."""
    h = dict(headers or {})
    if reset is not None:
        h["ratelimit-reset"] = str(reset)
        h["ratelimit-limit"] = "960"
    if remaining is not None:
        h["ratelimit-remaining"] = str(remaining)
    if body is None and status == 429:
        body = {"error": {"message": "Rate Limit Exceeded", "code": 2020}}
    if isinstance(body, str):
        return httpx.Response(status, text=body, headers=h)
    return httpx.Response(status, content=json.dumps(body or {}).encode(),
                          headers={**h, "content-type": "application/json"})


def make_client(fake: FakePD, **overrides) -> tuple[PagerDutyClient, list[float]]:
    """Client whose clock only moves when it sleeps; jitter always takes its maximum."""
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    client = PagerDutyClient(
        Settings(api_token="test-token", **overrides),
        transport=fake.transport(),
        sleep=sleep,
        clock=lambda: now[0],
        rand=lambda a, b: b,
    )
    return client, sleeps


@pytest.fixture
def fake() -> FakePD:
    return FakePD()
