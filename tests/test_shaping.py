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
