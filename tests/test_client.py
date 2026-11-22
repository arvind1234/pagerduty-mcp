import httpx
import pytest

from pd_mcp.client import PagerDutyError
from tests.conftest import make_client, rl


# --- Task 2: requests, error mapping, retries ------------------------------------------

def test_sends_auth_and_accept_headers(fake):
    fake.add("/services", {"services": []})
    client, _ = make_client(fake)
    assert client.get("/services") == {"services": []}
    req = fake.requests[0]
    assert req.headers["Authorization"] == "Token token=test-token"
    assert req.headers["Accept"] == "application/vnd.pagerduty+json;version=2"
    assert req.method == "GET"


def test_429_with_reset_waits_reset_plus_jitter(fake):
    fake.add("/services", rl(reset=3), {"services": []})
    client, sleeps = make_client(fake)
    assert client.get("/services") == {"services": []}
    assert sleeps == [3.5]


def test_429_without_headers_backs_off_2_then_4(fake):
    fake.add("/x", rl(), rl(), {"ok": 1})
    client, sleeps = make_client(fake)
    assert client.get("/x") == {"ok": 1}
    assert sleeps == [2.0, 4.0]


def test_429_without_headers_stops_when_budget_exceeded(fake):
    fake.add("/x", rl())
    client, sleeps = make_client(fake)
    with pytest.raises(PagerDutyError) as e:
        client.get("/x")
    assert e.value.code == "rate_limited"
    assert e.value.retry_after_seconds == 8.0
    assert sleeps == [2.0, 4.0]
    assert len(fake.requests) == 3


def test_5xx_retries_short_backoff(fake):
    fake.add("/x", rl(500), rl(502), rl(504), {"ok": 1})
    client, sleeps = make_client(fake)
    assert client.get("/x") == {"ok": 1}
    assert sleeps == [0.5, 1.0, 2.0]


def test_5xx_gives_up_after_3_retries(fake):
    fake.add("/x", rl(500))
    client, _ = make_client(fake)
    with pytest.raises(PagerDutyError) as e:
        client.get("/x")
    assert e.value.code == "upstream_unavailable"
    assert len(fake.requests) == 4


def test_503_honours_retry_after(fake):
    fake.add("/x", rl(503, headers={"Retry-After": "1"}), {"ok": 1})
    client, sleeps = make_client(fake)
    assert client.get("/x") == {"ok": 1}
    assert sleeps == [1.0]


def test_html_502_body_is_retried_not_parsed(fake):
    fake.add("/x", rl(502, body="<html>bad gateway</html>"), {"ok": 1})
    client, _ = make_client(fake)
    assert client.get("/x") == {"ok": 1}


def test_connect_error_is_retried(fake):
    fake.add("/x", httpx.ConnectError("boom"), {"ok": 1})
    client, _ = make_client(fake)
    assert client.get("/x") == {"ok": 1}


@pytest.mark.parametrize("status,code", [
    (401, "auth_failed"), (403, "auth_failed"), (404, "not_found"), (400, "bad_request"),
])
def test_non_retryable(fake, status, code):
    fake.add("/x", rl(status, body={"error": {"message": "nope"}}))
    client, sleeps = make_client(fake)
    with pytest.raises(PagerDutyError) as e:
        client.get("/x")
    assert e.value.code == code
    assert len(fake.requests) == 1
    assert sleeps == []


def test_error_to_dict_rounds_retry_after_up():
    assert PagerDutyError("rate_limited", "m", 17.2).to_dict() == {
        "error": "rate_limited", "message": "m", "retry_after_seconds": 18,
    }


def test_error_to_dict_without_retry_after():
    assert PagerDutyError("not_found", "m").to_dict() == {"error": "not_found", "message": "m"}


# --- Task 3: shared cooldown, per-tool-call deadline, throttle ---------------------------

def test_cooldown_blocks_next_call_without_request(fake):
    fake.add("/x", rl(reset=30))
    client, _ = make_client(fake)
    with pytest.raises(PagerDutyError) as e1:
        client.get("/x")
    assert e1.value.retry_after_seconds == pytest.approx(30.5)
    with pytest.raises(PagerDutyError) as e2:
        client.get("/x")
    assert e2.value.code == "rate_limited"
    assert e2.value.retry_after_seconds == pytest.approx(30)
    assert len(fake.requests) == 1


def test_cooldown_waits_when_within_budget(fake):
    fake.add("/x", {"ok": 1})
    client, sleeps = make_client(fake)
    client.blocked_until = 4.0
    assert client.get("/x") == {"ok": 1}
    assert sleeps == [4.0]


def test_deadline_budget_is_shared_across_calls(fake):
    fake.add("/a", rl(), {"ok": 1})
    fake.add("/b", rl(), rl(), {"ok": 1})
    client, sleeps = make_client(fake)
    with client.deadline(5):
        client.get("/a")
        with pytest.raises(PagerDutyError):
            client.get("/b")
    assert sleeps == [2.0, 2.0]


def test_budget_resets_outside_deadline(fake):
    fake.add("/a", rl(), {"ok": 1})
    client, sleeps = make_client(fake)
    with client.deadline(5):
        client.get("/a")
    fake.add("/b", rl(), rl(), {"ok": 1})
    client.get("/b")  # fresh 10s budget: 2 + 4 fits
    assert sleeps == [2.0, 2.0, 4.0]


def test_throttle_pauses_when_remaining_low(fake):
    fake.add("/x", rl(200, reset=10, remaining=5, body={"ok": 1}))
    fake.add("/y", rl(200, reset=1, remaining=2, body={"ok": 1}))
    client, sleeps = make_client(fake)
    client.get("/x")
    assert sleeps == [1.0]
    client.get("/y")
    assert sleeps[-1] == 0.5


def test_no_throttle_when_remaining_high(fake):
    fake.add("/x", rl(200, reset=10, remaining=900, body={"ok": 1}))
    client, sleeps = make_client(fake)
    client.get("/x")
    assert sleeps == []


# --- Task 4: pagination ------------------------------------------------------------------

def _paged(total: int, fail_once_at: int | None = None, always_fail_at: int | None = None):
    """Route serving `total` fake services in offset/limit pages."""
    failed = set()

    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        limit = int(request.url.params["limit"])
        if offset == always_fail_at:
            return rl(500)
        if offset == fail_once_at and offset not in failed:
            failed.add(offset)
            return rl(reset=1)
        items = [{"id": f"S{i}"} for i in range(offset, min(offset + limit, total))]
        return httpx.Response(200, json={"services": items, "offset": offset, "limit": limit,
                                         "more": offset + limit < total})
    return handler


def _offsets(fake):
    return [int(r.url.params["offset"]) for r in fake.requests]


def test_paginates_until_more_false(fake):
    fake.add("/services", _paged(250))
    client, _ = make_client(fake)
    items, truncated = client.paginate("/services", "services")
    assert len(items) == 250 and truncated is False
    assert _offsets(fake) == [0, 100, 200]
    assert {r.url.params["limit"] for r in fake.requests} == {"100"}


def test_429_mid_pagination_retries_only_that_page(fake):
    fake.add("/services", _paged(250, fail_once_at=100))
    client, _ = make_client(fake)
    items, _ = client.paginate("/services", "services")
    assert len(items) == 250
    assert _offsets(fake) == [0, 100, 100, 200]


def test_max_items_truncates(fake):
    fake.add("/services", _paged(250))
    client, _ = make_client(fake)
    items, truncated = client.paginate("/services", "services", max_items=120)
    assert len(items) == 120 and truncated is True


def test_page_failure_raises_not_partial(fake):
    fake.add("/services", _paged(250, always_fail_at=100))
    client, _ = make_client(fake)
    with pytest.raises(PagerDutyError) as e:
        client.paginate("/services", "services")
    assert e.value.code == "upstream_unavailable"


def test_passes_filters_through(fake):
    fake.add("/incidents", {"incidents": [], "more": False})
    client, _ = make_client(fake)
    client.paginate("/incidents", "incidents",
                    [("statuses[]", "triggered"), ("statuses[]", "acknowledged")])
    assert fake.requests[0].url.params.get_list("statuses[]") == ["triggered", "acknowledged"]


# --- Final review fixes -------------------------------------------------------------------
import threading  # noqa: E402
import time as real_time  # noqa: E402


def test_call_queued_on_lock_does_not_send_after_429(fake):
    """B passes the cooldown check while A holds the lock; once A gets a 429, B must not send."""
    client, _ = make_client(fake)
    b_result = {}

    def run_b():
        try:
            client.get("/b")
        except PagerDutyError as e:
            b_result["error"] = e

    b_thread = threading.Thread(target=run_b)

    def a_handler(request):
        b_thread.start()
        real_time.sleep(0.2)  # let B pass the pre-lock cooldown check and block on the lock
        return rl(reset=30)

    fake.add("/a", a_handler)
    fake.add("/b", {"ok": 1})
    with pytest.raises(PagerDutyError):
        client.get("/a")
    b_thread.join(timeout=5)
    assert [r.url.path for r in fake.requests] == ["/a"]
    assert b_result["error"].code == "rate_limited"


def test_429_without_headers_sets_shared_cooldown(fake):
    fake.add("/x", rl())
    client, _ = make_client(fake, max_retries=0)
    with pytest.raises(PagerDutyError) as e:
        client.get("/x")
    assert e.value.retry_after_seconds == 2.0
    with client.deadline(1), pytest.raises(PagerDutyError) as e2:
        client.get("/x")  # 2s cooldown left, only 1s of budget: fail without sending
    assert e2.value.code == "rate_limited"
    assert len(fake.requests) == 1


def test_2xx_with_non_json_body_is_upstream_unavailable(fake):
    fake.add("/x", httpx.Response(200, text="<html>captive portal</html>"))
    client, _ = make_client(fake)
    with pytest.raises(PagerDutyError) as e:
        client.get("/x")
    assert e.value.code == "upstream_unavailable"


def test_4xx_with_string_error_body(fake):
    fake.add("/x", rl(400, body={"error": "bad"}))
    client, _ = make_client(fake)
    with pytest.raises(PagerDutyError) as e:
        client.get("/x")
    assert e.value.code == "bad_request"
