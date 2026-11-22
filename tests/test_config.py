import pytest

from pd_mcp.config import Settings, load_settings


def test_defaults():
    s = load_settings({"PAGERDUTY_API_TOKEN": "tok"})
    assert s == Settings(api_token="tok")
    assert (s.max_retries, s.wait_budget_seconds, s.throttle_remaining_threshold) == (3, 10.0, 20)


def test_env_overrides():
    s = load_settings({
        "PAGERDUTY_API_TOKEN": "tok",
        "PD_MAX_RETRIES": "5",
        "PD_WAIT_BUDGET_SECONDS": "2.5",
        "PD_SERVICE_CACHE_TTL_SECONDS": "0",
    })
    assert (s.max_retries, s.wait_budget_seconds, s.service_cache_ttl_seconds) == (5, 2.5, 0.0)


@pytest.mark.parametrize("env", [{}, {"PAGERDUTY_API_TOKEN": "  "}])
def test_missing_token(env):
    with pytest.raises(ValueError, match="PAGERDUTY_API_TOKEN is not set"):
        load_settings(env)
