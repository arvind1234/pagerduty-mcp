import json

import pytest

from pd_mcp.config import Settings
from pd_mcp.server import build_server, main
from pd_mcp.tools import Tools
from tests.conftest import make_client, rl
from tests.fixtures import service


@pytest.fixture
def anyio_backend():
    return "asyncio"


def server_for(fake):
    client, _ = make_client(fake)
    return build_server(Tools(client, Settings(api_token="t")))


def result_json(result) -> dict:
    return json.loads(result.content[0].text)


@pytest.mark.anyio
async def test_lists_five_read_only_tools(fake):
    tools = await server_for(fake).list_tools()
    assert sorted(t.name for t in tools) == [
        "get_incident_context", "get_incident_status_board", "list_open_incidents",
        "list_services", "who_is_on_call"]
    assert all(t.annotations.read_only_hint for t in tools)
    by_name = {t.name: t for t in tools}
    assert "list_services first" in by_name["who_is_on_call"].description
    assert "logs" in by_name["get_incident_context"].description


@pytest.mark.anyio
async def test_rate_limit_becomes_structured_result(fake):
    fake.add("/services", rl(reset=30))
    result = await server_for(fake).call_tool("list_services", {})
    data = result_json(result)
    assert data["error"] == "rate_limited"
    assert data["retry_after_seconds"] == 31


@pytest.mark.anyio
async def test_ambiguous_becomes_result(fake):
    fake.add("/services", {"services": [service("S1", "Widget Pro Beta", "E1"),
                                        service("S2", "Widget Pro 10", "E2")], "more": False})
    result = await server_for(fake).call_tool("who_is_on_call", {"service": "Widget Pro"})
    assert result_json(result)["ambiguous"] is True


@pytest.mark.anyio
async def test_success_returns_tool_data(fake):
    fake.add("/services", {"services": [service("S1", "Widget Pro Beta", "E1")], "more": False})
    result = await server_for(fake).call_tool("list_services", {})
    assert result_json(result)["count"] == 1


def test_main_without_token_exits_cleanly(monkeypatch, capsys):
    monkeypatch.delenv("PAGERDUTY_API_TOKEN", raising=False)
    with pytest.raises(SystemExit) as e:
        main()
    assert e.value.code == 1
    assert "PAGERDUTY_API_TOKEN is not set" in capsys.readouterr().err


@pytest.mark.anyio
async def test_unexpected_exception_becomes_internal_error(fake):
    fake.add("/services", {"services": [{"no_id_or_name": True}], "more": False})
    result = await server_for(fake).call_tool("list_services", {})
    data = result_json(result)
    assert data["error"] == "internal_error"
