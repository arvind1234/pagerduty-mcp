"""Smoke tests against the real PagerDuty API. Run with: PD_LIVE=1 uv run pytest tests/test_live.py

Read-only, and the test account is shared, so assertions are structural only.
"""

import os

import pytest

from pd_mcp.client import PagerDutyClient
from pd_mcp.config import load_settings
from pd_mcp.tools import Tools

pytestmark = pytest.mark.skipif(os.environ.get("PD_LIVE") != "1", reason="set PD_LIVE=1 to hit the real API")


@pytest.fixture(scope="module")
def tools():
    settings = load_settings()
    return Tools(PagerDutyClient(settings), settings)


def test_live_list_services(tools):
    assert tools.list_services()["count"] > 0


def test_live_who_is_on_call(tools):
    out = tools.who_is_on_call(tools.list_services()["services"][0]["id"])
    assert "levels" in out


def test_live_open_incidents(tools):
    assert "incidents" in tools.list_open_incidents()


def test_live_incident_context(tools):
    incidents = tools.list_open_incidents()["incidents"]
    if not incidents:
        pytest.skip("no open incidents in the test account")
    out = tools.get_incident_context(str(incidents[0]["number"]))
    assert set(out) == {"incident", "alerts", "links", "notes", "timeline", "counts"}


def test_live_status_board(tools):
    out = tools.get_incident_status_board(priorities=[])
    assert set(out["summary"]) >= {"total", "pct_acknowledged"}
    for row in out["rows"]:
        assert "primary_on_call" in row
