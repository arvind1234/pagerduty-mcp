from datetime import datetime, timezone

import pytest

from pd_mcp.client import PagerDutyError
from pd_mcp.config import Settings
from pd_mcp.tools import AmbiguousMatch, Tools
from tests.conftest import make_client
from tests.fixtures import oncall, service, user

SERVICES = [
    service("PG6HW8H", "Widget Pro Beta", "P24Y8QQ", status="critical"),
    service("PJCSLRA", "Widget Pro 10", "P2JBBS2"),
    service("PAH6793", "Default Mobilization", "PDGSC5W"),
    service("PDIS001", "Legacy Billing", "PEPDIS1", status="disabled"),
]
KYLE = user("P8FOW6X", "Kyle Martinez", "kyle.martinez@example.com", "4155550028")
SAM = user("P560VU7", "Samuel Huang", "samuel.huang@example.com", "4155550039")
NOW = datetime(2026, 11, 22, 11, 0, tzinfo=timezone.utc)


def make_tools(fake, services=SERVICES):
    fake.add("/services", {"services": services, "more": False})
    client, _ = make_client(fake)
    clock = [0.0]
    tools = Tools(client, Settings(api_token="t"), now=lambda: NOW, clock=lambda: clock[0])
    return tools, clock


def paths(fake, path):
    return [r for r in fake.requests if r.url.path == path]


# --- Task 5: list_services, resolve_service, who_is_on_call ------------------------------

def test_list_services_shape_and_query(fake):
    tools, _ = make_tools(fake)
    out = tools.list_services("pro")
    assert out["count"] == 2
    assert out["services"][0] == {
        "id": "PG6HW8H", "name": "Widget Pro Beta", "status": "critical",
        "escalation_policy": {"id": "P24Y8QQ", "name": "Widget Pro Beta Escalation"},
    }


def test_list_services_all(fake):
    tools, _ = make_tools(fake)
    assert tools.list_services()["count"] == 4


def test_services_are_cached(fake):
    tools, clock = make_tools(fake)
    tools.list_services()
    tools.list_services()
    assert len(paths(fake, "/services")) == 1
    clock[0] = 61
    tools.list_services()
    assert len(paths(fake, "/services")) == 2


@pytest.mark.parametrize("q", ["PG6HW8H", "widget pro beta", "  widget PRO beta "])
def test_resolve_service_exact(fake, q):
    tools, _ = make_tools(fake)
    assert tools.resolve_service(q)["id"] == "PG6HW8H"


def test_resolve_service_substring(fake):
    tools, _ = make_tools(fake)
    assert tools.resolve_service("mobilization")["id"] == "PAH6793"


def test_resolve_service_ambiguous(fake):
    tools, _ = make_tools(fake)
    with pytest.raises(AmbiguousMatch) as e:
        tools.resolve_service("Widget Pro")
    assert e.value.to_dict() == {"ambiguous": True, "candidates": [
        {"id": "PG6HW8H", "name": "Widget Pro Beta"}, {"id": "PJCSLRA", "name": "Widget Pro 10"}]}


def test_resolve_service_not_found(fake):
    tools, _ = make_tools(fake)
    with pytest.raises(PagerDutyError) as e:
        tools.resolve_service("Payments")
    assert e.value.code == "not_found"
    assert "list_services" in e.value.message


def test_who_is_on_call(fake):
    tools, _ = make_tools(fake)
    fake.add("/oncalls", {"oncalls": [oncall("P24Y8QQ", 1, KYLE), oncall("P24Y8QQ", 1, SAM)], "more": False})
    out = tools.who_is_on_call("Widget Pro Beta")
    req = paths(fake, "/oncalls")[0]
    assert req.url.params.get_list("include[]") == ["users", "contact_methods"]
    assert req.url.params.get_list("escalation_policy_ids[]") == ["P24Y8QQ"]
    assert out["service"] == {"id": "PG6HW8H", "name": "Widget Pro Beta", "status": "critical"}
    assert out["escalation_policy"] == {"id": "P24Y8QQ", "name": "Widget Pro Beta Escalation"}
    first = out["levels"][0]["on_call"][0]
    assert first["first_name"] == "Kyle"
    assert first["contact_methods"]["phone"] == ["+1 4155550028"]
    assert len(out["levels"][0]["on_call"]) == 2
    assert "warning" not in out and "message" not in out


def test_who_is_on_call_nobody(fake):
    tools, _ = make_tools(fake)
    fake.add("/oncalls", {"oncalls": [], "more": False})
    out = tools.who_is_on_call("Default Mobilization")
    assert out["levels"] == []
    assert out["message"] == "No one is currently on call for Default Mobilization"


@pytest.mark.parametrize("status", ["disabled", "maintenance"])
def test_who_is_on_call_warns_when_service_wont_page(fake, status):
    svcs = [service("PX", "Legacy Billing", "PEPX", status=status)]
    tools, _ = make_tools(fake, svcs)
    fake.add("/oncalls", {"oncalls": [oncall("PEPX", 1, KYLE)], "more": False})
    out = tools.who_is_on_call("Legacy Billing")
    assert out["warning"] == f"Service is {status}; it will not page anyone right now."
