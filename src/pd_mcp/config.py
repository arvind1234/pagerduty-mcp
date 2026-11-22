"""Settings for the PagerDuty MCP server, read from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class Settings:
    api_token: str
    base_url: str = "https://api.pagerduty.com"
    # Retry / rate-limit behaviour (see README "Rate limits and retries").
    max_retries: int = 3
    wait_budget_seconds: float = 10.0
    server_error_base_seconds: float = 0.5
    rate_limit_fallback_base_seconds: float = 2.0
    throttle_remaining_threshold: int = 20
    request_timeout_seconds: float = 5.0
    service_cache_ttl_seconds: float = 60.0


# env var name -> (Settings field, type converter)
_OVERRIDES = {
    "PD_MAX_RETRIES": ("max_retries", int),
    "PD_WAIT_BUDGET_SECONDS": ("wait_budget_seconds", float),
    "PD_SERVER_ERROR_BASE_SECONDS": ("server_error_base_seconds", float),
    "PD_RATE_LIMIT_FALLBACK_BASE_SECONDS": ("rate_limit_fallback_base_seconds", float),
    "PD_THROTTLE_REMAINING_THRESHOLD": ("throttle_remaining_threshold", int),
    "PD_REQUEST_TIMEOUT_SECONDS": ("request_timeout_seconds", float),
    "PD_SERVICE_CACHE_TTL_SECONDS": ("service_cache_ttl_seconds", float),
}


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Build Settings from the environment. Raises ValueError if the token is missing."""
    env = os.environ if env is None else env
    token = env.get("PAGERDUTY_API_TOKEN", "").strip()
    if not token:
        raise ValueError("PAGERDUTY_API_TOKEN is not set")
    overrides = {
        field: convert(env[name])
        for name, (field, convert) in _OVERRIDES.items()
        if env.get(name, "").strip()
    }
    return Settings(api_token=token, **overrides)
