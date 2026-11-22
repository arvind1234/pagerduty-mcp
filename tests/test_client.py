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
