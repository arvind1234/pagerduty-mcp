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


# --- Task 6: list_open_incidents, assigned_to --------------------------------------------
from tests.conftest import rl  # noqa: E402
from tests.fixtures import incident  # noqa: E402


def test_list_open_incidents_filters_are_server_side(fake):
    tools, _ = make_tools(fake)
    fake.add("/incidents", {"incidents": [incident("Q1", 6, "t", "PG6HW8H", "Widget Pro Beta", "P24Y8QQ")],
                            "more": False})
    out = tools.list_open_incidents(service="Widget Pro Beta", urgency="high")
    p = paths(fake, "/incidents")[0].url.params
    assert p.get_list("statuses[]") == ["triggered", "acknowledged"]
    assert p.get_list("service_ids[]") == ["PG6HW8H"]
    assert p.get_list("urgencies[]") == ["high"]
    assert out["count"] == 1 and out["truncated"] is False
    assert out["incidents"][0]["number"] == 6


def test_list_open_incidents_empty_message(fake):
    tools, _ = make_tools(fake)
    fake.add("/incidents", {"incidents": [], "more": False})
    out = tools.list_open_incidents(urgency="high")
    assert out["incidents"] == []
    assert out["message"] == "No open incidents matching urgency=high"


def test_assigned_to_me_with_account_token(fake):
    tools, _ = make_tools(fake)
    fake.add("/users/me", rl(400, body={"error": {"message": "account-level access token"}}))
    with pytest.raises(PagerDutyError) as e:
        tools.list_open_incidents(assigned_to="me")
    assert e.value.code == "identity_unknown"
    assert "name or email" in e.value.message


def test_assigned_to_me_with_user_token_is_cached(fake):
    tools, _ = make_tools(fake)
    fake.add("/users/me", {"user": {"id": "P8FOW6X", "name": "Kyle Martinez"}})
    fake.add("/incidents", {"incidents": [], "more": False})
    tools.list_open_incidents(assigned_to="me")
    tools.list_open_incidents(assigned_to="ME")
    assert len(paths(fake, "/users/me")) == 1
    assert paths(fake, "/incidents")[0].url.params.get_list("user_ids[]") == ["P8FOW6X"]


def test_assigned_to_name(fake):
    tools, _ = make_tools(fake)
    fake.add("/users", {"users": [KYLE], "more": False})
    fake.add("/incidents", {"incidents": [], "more": False})
    tools.list_open_incidents(assigned_to="Kyle")
    assert paths(fake, "/users")[0].url.params["query"] == "Kyle"
    assert paths(fake, "/incidents")[0].url.params.get_list("user_ids[]") == ["P8FOW6X"]


def test_assigned_to_ambiguous(fake):
    tools, _ = make_tools(fake)
    fake.add("/users", {"users": [KYLE, SAM], "more": False})
    with pytest.raises(AmbiguousMatch):
        tools.list_open_incidents(assigned_to="example.com")


def test_assigned_to_unknown(fake):
    tools, _ = make_tools(fake)
    fake.add("/users", {"users": [], "more": False})
    with pytest.raises(PagerDutyError) as e:
        tools.list_open_incidents(assigned_to="Nobody")
    assert e.value.code == "not_found"


def test_limit_clamped(fake):
    tools, _ = make_tools(fake)
    many = [incident(f"Q{i}", i, "t", "S", "Svc", "EP") for i in range(100)]
    fake.add("/incidents", {"incidents": many, "more": True})
    out = tools.list_open_incidents(limit=500)
    assert out["count"] == 100 and out["truncated"] is True
    assert len(paths(fake, "/incidents")) == 1

def test_open_incidents_next_offset_when_more(fake):
    tools, _ = make_tools(fake)
    page1 = [incident(f"Q{i}", i, "t", "S", "Svc", "EP") for i in range(49)]
    page2 = [incident(f"Q{i}", i, "t", "S", "Svc", "EP") for i in range(49, 98)]
    page3 = [incident(f"Q{i}", i, "t", "S", "Svc", "EP") for i in range(98, 125)]
    fake.add("/incidents", {"incidents": page1, "more": True},
                           {"incidents": page2, "more": True},
                           {"incidents": page3, "more": False})

    out1 = tools.list_open_incidents(limit=49)
    out2 = tools.list_open_incidents(limit=49, offset=out1["next_offset"])
    out3 = tools.list_open_incidents(limit=49, offset=out2["next_offset"])
    sent = [int(r.url.params.get("offset")) for r in paths(fake, "/incidents")]
    assert sent == [0, 49, 98]
    assert out1["next_offset"] == 49
    assert out2["next_offset"] == 98
    assert out3["next_offset"] is None
    assert out1["count"] + out2["count"] + out3["count"] == 125


# --- Task 7: get_incident_context --------------------------------------------------------
from tests.fixtures import alert  # noqa: E402

INC6 = incident("Q1V5DUDCJXCNJT", 6, "This is an open incident", "PG6HW8H", "Widget Pro Beta", "P24Y8QQ",
                assignees=("Kyle Martinez",))


def add_context_routes(fake, inc=INC6, alerts=()):
    fake.add("/incidents/6", {"incident": inc})
    fake.add(f"/incidents/{inc['id']}", {"incident": inc})
    fake.add(f"/incidents/{inc['id']}/alerts", {"alerts": list(alerts), "more": False})
    fake.add(f"/incidents/{inc['id']}/notes", {"notes": [
        {"id": "N1", "user": {"summary": "Kyle Martinez"}, "content": "Looking", "created_at": "2026-11-22T10:10:00Z"}]})
    fake.add(f"/incidents/{inc['id']}/log_entries", {"log_entries": [
        {"type": "notify_log_entry", "created_at": "2026-11-22T10:01:00Z", "summary": "Notified Kyle Martinez by phone."},
        {"type": "trigger_log_entry", "created_at": "2026-11-22T10:00:00Z", "summary": "Triggered through the website."}],
        "more": False})


@pytest.mark.parametrize("ref,path", [("6", "/incidents/6"), ("#6", "/incidents/6"), (" 6 ", "/incidents/6"),
                                      ("Q1V5DUDCJXCNJT", "/incidents/Q1V5DUDCJXCNJT")])
def test_incident_ref_normalised(fake, ref, path):
    tools, _ = make_tools(fake)
    add_context_routes(fake)
    tools.get_incident_context(ref)
    assert fake.requests[0].url.path == path


def test_context_makes_four_requests_using_real_id(fake):
    tools, _ = make_tools(fake)
    add_context_routes(fake)
    out = tools.get_incident_context("6")
    assert [r.url.path for r in fake.requests] == [
        "/incidents/6", "/incidents/Q1V5DUDCJXCNJT/alerts",
        "/incidents/Q1V5DUDCJXCNJT/notes", "/incidents/Q1V5DUDCJXCNJT/log_entries"]
    assert fake.requests[1].url.params["limit"] == "10"
    assert fake.requests[3].url.params["limit"] == "20"
    assert set(out) == {"incident", "alerts", "links", "notes", "timeline", "counts"}
    assert out["incident"]["number"] == 6
    assert out["incident"]["escalation_policy"] == {"id": "P24Y8QQ", "name": "Widget Pro Beta Escalation"}
    assert out["incident"]["html_url"] == "https://pd.example/incidents/Q1V5DUDCJXCNJT"
    assert out["notes"] == [{"author": "Kyle Martinez", "created_at": "2026-11-22T10:10:00Z", "content": "Looking"}]
    assert out["counts"] == {"alerts_shown": 0, "notes_shown": 1, "timeline_shown": 2}


def test_context_extracts_telemetry_and_links(fake):
    tools, _ = make_tools(fake)
    add_context_routes(fake, alerts=[alert("A1", "Error rate high", details={"error_rate": "12%"},
                                           links=(("Grafana", "https://grafana.example/d/1"),
                                                  ("Runbook", "https://wiki.example/rb")))])
    out = tools.get_incident_context("6")
    assert out["alerts"][0]["details"] == {"error_rate": "12%"}
    assert out["links"] == [
        {"text": "Grafana", "href": "https://grafana.example/d/1", "source_alert_id": "A1"},
        {"text": "Runbook", "href": "https://wiki.example/rb", "source_alert_id": "A1"}]


def test_context_bridge_present_and_absent(fake):
    tools, _ = make_tools(fake)
    add_context_routes(fake)
    assert tools.get_incident_context("6")["incident"]["conference_bridge"] is None
    bridge = {"conference_number": "+1 555 0100", "conference_url": "https://zoom.example/j/1"}
    fake2 = type(fake)()
    tools2, _ = make_tools(fake2)
    add_context_routes(fake2, inc={**INC6, "conference_bridge": bridge})
    assert tools2.get_incident_context("6")["incident"]["conference_bridge"] == bridge


def test_context_timeline_types(fake):
    tools, _ = make_tools(fake)
    add_context_routes(fake)
    out = tools.get_incident_context("6")
    assert out["timeline"][0] == {"at": "2026-11-22T10:01:00Z", "type": "notify",
                                  "summary": "Notified Kyle Martinez by phone."}


def test_incident_not_found(fake):
    tools, _ = make_tools(fake)
    with pytest.raises(PagerDutyError) as e:
        tools.get_incident_context("999")
    assert e.value.code == "not_found"


# --- Task 8: get_incident_status_board ---------------------------------------------------
BOARD_SERVICES = [service("SA", "A", "EPA", status="critical"), service("SB", "B", "EPB", status="critical")]
BRIDGE = {"conference_number": "+1 555 0100", "conference_url": "https://zoom.example/j/1"}
I1 = incident("I1", 1, "Checkout errors", "SA", "A", "EPA", priority="P1", created_at="2026-11-22T10:18:00Z")
I2 = incident("I2", 2, "Slow search", "SA", "A", "EPA", priority="P1", status="acknowledged",
              acked_by="Samuel Huang", created_at="2026-11-22T10:00:00Z")
I3 = incident("I3", 3, "Login down", "SB", "B", "EPB", priority="P1", created_at="2026-11-22T10:40:00Z",
              bridge=BRIDGE)
I4 = incident("I4", 4, "Disk filling", "SB", "B", "EPB", priority=None, urgency="high")
I5 = incident("I5", 5, "Minor", "SB", "B", "EPB", priority="P3", urgency="low")


def make_board(fake, incidents=(I1, I2, I3, I4, I5)):
    tools, _ = make_tools(fake, BOARD_SERVICES)
    fake.add("/incidents", {"incidents": list(incidents), "more": False})
    fake.add("/oncalls", {"oncalls": [oncall("EPA", 1, SAM), oncall("EPB", 1, KYLE)], "more": False})
    return tools


def test_board_rows_ranked(fake):
    out = make_board(fake).get_incident_status_board()
    assert [r["incident"]["id"] for r in out["rows"]] == ["I1", "I3", "I2"]


def test_board_summary(fake):
    out = make_board(fake).get_incident_status_board()
    assert out["summary"] == {"total": 3, "acknowledged": 1, "pct_acknowledged": 33,
                              "oldest_unacked_minutes": 42, "services_affected": 2,
                              "total_services": 2, "truncated": False}


def test_board_total_services_counts_unaffected_services(fake):
    tools, _ = make_tools(fake, BOARD_SERVICES + [service("SC", "C", "EPC")])
    fake.add("/incidents", {"incidents": [I1], "more": False})
    fake.add("/oncalls", {"oncalls": [oncall("EPA", 1, SAM)], "more": False})
    summary = tools.get_incident_status_board()["summary"]
    assert (summary["services_affected"], summary["total_services"]) == (1, 3)


def test_board_empty_still_reports_total_services(fake):
    out = make_board(fake, incidents=()).get_incident_status_board()
    assert out["summary"]["total_services"] == 2


def test_board_other_open(fake):
    out = make_board(fake).get_incident_status_board()
    assert out["other_open"] == {"unprioritized_high_urgency": 1, "other_priorities": 1}


def test_board_by_service(fake):
    out = make_board(fake).get_incident_status_board()
    assert {"service": "A", "incidents": 2, "acknowledged": 1} in out["by_service"]
    assert {"service": "B", "incidents": 1, "acknowledged": 0} in out["by_service"]


def test_board_oncall_single_batched_request(fake):
    make_board(fake).get_incident_status_board()
    oncall_reqs = paths(fake, "/oncalls")
    assert len(oncall_reqs) == 1
    assert sorted(oncall_reqs[0].url.params.get_list("escalation_policy_ids[]")) == ["EPA", "EPB"]
    assert oncall_reqs[0].url.params.get_list("include[]") == ["users", "contact_methods"]
    assert len(paths(fake, "/incidents")) == 1


def test_board_row_fields(fake):
    out = make_board(fake).get_incident_status_board()
    row = next(r for r in out["rows"] if r["incident"]["id"] == "I3")
    assert row["service"] == {"id": "SB", "name": "B", "status": "critical"}
    assert row["incident"] == {"id": "I3", "number": 3, "title": "Login down"}
    assert (row["priority"], row["urgency"], row["status"]) == ("P1", "high", "triggered")
    assert row["conference_bridge"] == BRIDGE
    assert row["primary_on_call"] == [{"name": "Kyle Martinez", "phone": "+1 4155550028"}]
    assert row["age_minutes"] == 20
    assert row["acknowledged_by"] == []
    acked = next(r for r in out["rows"] if r["incident"]["id"] == "I2")
    assert acked["acknowledged_by"] == [{"name": "Samuel Huang", "at": "2026-11-22T10:05:00Z"}]
    assert acked["conference_bridge"] is None


def test_board_empty(fake):
    out = make_board(fake, incidents=(I4,)).get_incident_status_board()
    assert out["rows"] == []
    assert out["message"] == "No open P1 incidents"
    assert out["summary"]["pct_acknowledged"] is None
    assert out["summary"]["oldest_unacked_minutes"] is None
    assert out["other_open"]["unprioritized_high_urgency"] == 1
    assert paths(fake, "/oncalls") == []


def test_board_all_priorities(fake):
    out = make_board(fake).get_incident_status_board(priorities=[])
    assert len(out["rows"]) == 5
    assert out["other_open"] == {"unprioritized_high_urgency": 0, "other_priorities": 0}


def test_board_priority_case_insensitive(fake):
    out = make_board(fake).get_incident_status_board(priorities=["p1", "P3"])
    assert len(out["rows"]) == 4


# --- Final review fixes -------------------------------------------------------------------

def test_assigned_to_me_rate_limited_is_not_identity_unknown(fake):
    tools, _ = make_tools(fake)
    fake.add("/users/me", rl(reset=30))
    with pytest.raises(PagerDutyError) as e:
        tools.list_open_incidents(assigned_to="me")
    assert e.value.code == "rate_limited"


@pytest.mark.parametrize("ref", ["", "   ", "#", "../services", "6/alerts", "6?x=1"])
def test_bad_incident_ref_rejected_without_request(fake, ref):
    tools, _ = make_tools(fake)
    with pytest.raises(PagerDutyError) as e:
        tools.get_incident_context(ref)
    assert e.value.code == "bad_request"
    assert fake.requests == []


def test_board_reports_truncation(fake):
    tools, _ = make_tools(fake, BOARD_SERVICES)
    many = [incident(f"I{i}", i, "t", "SA", "A", "EPA", priority="P1") for i in range(100)]
    fake.add("/incidents", {"incidents": many, "more": True})
    fake.add("/oncalls", {"oncalls": [], "more": False})
    out = tools.get_incident_status_board()
    assert out["summary"]["truncated"] is True
    assert "first 1000" in out["warning"]


def test_board_not_truncated_by_default(fake):
    out = make_board(fake).get_incident_status_board()
    assert out["summary"]["truncated"] is False
    assert "warning" not in out
