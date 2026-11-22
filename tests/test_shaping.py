from pd_mcp.shaping import format_contact_methods, shape_oncall_levels, split_name
from tests.fixtures import oncall, user


def test_split_name():
    assert split_name("Kyle Martinez") == ("Kyle", "Martinez")
    assert split_name("Mary Ann Smith") == ("Mary", "Ann Smith")
    assert split_name("Cher") == ("Cher", "")
    assert split_name("  Kyle   Martinez ") == ("Kyle", "Martinez")


def test_contact_methods_formatting():
    methods = [
        {"type": "email_contact_method", "address": "k@example.com"},
        {"type": "phone_contact_method", "address": "4155550028", "country_code": 1},
        {"type": "sms_contact_method", "address": "4155550028", "country_code": 1},
        {"type": "push_notification_contact_method", "address": "iPhone"},
        {"type": "phone_contact_method", "address": "4155550000", "country_code": None},
    ]
    assert format_contact_methods(methods) == {
        "email": ["k@example.com"],
        "phone": ["+1 4155550028", "4155550000"],
        "sms": ["+1 4155550028"],
    }


def test_contact_methods_empty():
    assert format_contact_methods([]) == {"email": [], "phone": [], "sms": []}


def test_oncall_levels_sorted_and_deduped():
    kyle = user("U1", "Kyle Martinez", "k@example.com", "4155550028")
    sam = user("U2", "Samuel Huang", "s@example.com")
    out = shape_oncall_levels([
        oncall("EP", 2, sam),
        oncall("EP", 1, kyle, end="2026-11-23T09:00:00Z"),
        oncall("EP", 1, kyle, end="2026-11-23T09:00:00Z"),  # same user via a second schedule
    ])
    assert [lvl["level"] for lvl in out] == [1, 2]
    assert len(out[0]["on_call"]) == 1
    assert out[0]["on_call"][0] == {
        "first_name": "Kyle", "last_name": "Martinez", "email": "k@example.com",
        "until": "2026-11-23T09:00:00Z",
        "contact_methods": {"email": ["k@example.com"], "phone": ["+1 4155550028"], "sms": ["+1 4155550028"]},
    }


def test_oncall_user_without_contact_methods_or_surname():
    u = {"id": "U3", "name": "Cher", "email": "cher@example.com"}
    out = shape_oncall_levels([oncall("EP", 1, u)])
    person = out[0]["on_call"][0]
    assert (person["first_name"], person["last_name"]) == ("Cher", "")
    assert person["contact_methods"] == {"email": [], "phone": [], "sms": []}
    assert person["until"] is None


# --- Task 6: incident_summary ------------------------------------------------------------
from pd_mcp.shaping import incident_summary  # noqa: E402
from tests.fixtures import incident  # noqa: E402


def test_incident_summary_shape():
    inc = incident("Q1", 6, "Checkout down", "PG6HW8H", "Widget Pro Beta", "P24Y8QQ",
                   priority="P1", assignees=("Kyle Martinez", "Samuel Huang"))
    assert incident_summary(inc) == {
        "id": "Q1", "number": 6, "title": "Checkout down", "status": "triggered",
        "urgency": "high", "priority": "P1", "service": {"id": "PG6HW8H", "name": "Widget Pro Beta"},
        "created_at": "2026-11-22T10:00:00Z", "assigned_to": ["Kyle Martinez", "Samuel Huang"],
        "acknowledged_by": [],
    }


def test_incident_summary_ack_timeout_counts_as_unacked():
    inc = incident("Q1", 6, "t", "S", "Svc", "EP", status="triggered", acked_by="Kyle Martinez")
    assert incident_summary(inc)["acknowledged_by"] == []


def test_incident_summary_acknowledged():
    inc = incident("Q1", 6, "t", "S", "Svc", "EP", status="acknowledged", acked_by="Kyle Martinez")
    assert incident_summary(inc)["acknowledged_by"] == [{"name": "Kyle Martinez", "at": "2026-11-22T10:05:00Z"}]


# --- Task 7: alerts and links -------------------------------------------------------------
from pd_mcp.shaping import extract_links, shape_alert  # noqa: E402
from tests.fixtures import alert  # noqa: E402


def test_shape_alert():
    a = alert("A1", "Error rate high", details={"error_rate": "12%"})
    assert shape_alert(a) == {"id": "A1", "status": "triggered", "severity": "critical",
                              "created_at": "2026-11-22T10:00:00Z", "summary": "Error rate high",
                              "details": {"error_rate": "12%"}}


def test_alert_with_null_body():
    assert shape_alert({"id": "A", "status": "resolved", "body": None})["details"] is None


def test_extract_links_dedupes_by_href():
    a1 = alert("A1", "s", links=(("Grafana", "https://grafana.example/d/1"), ("Runbook", "https://wiki.example/rb")))
    a2 = alert("A2", "s", links=(("Grafana again", "https://grafana.example/d/1"),))
    a2["body"]["contexts"].append({"type": "image", "src": "https://img.example/x.png"})
    assert extract_links([a1, a2, {"id": "A3", "body": None}]) == [
        {"text": "Grafana", "href": "https://grafana.example/d/1", "source_alert_id": "A1"},
        {"text": "Runbook", "href": "https://wiki.example/rb", "source_alert_id": "A1"},
    ]
