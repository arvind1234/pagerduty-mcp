"""Pure functions that turn raw PagerDuty JSON into compact, LLM-friendly dicts.

No HTTP here, so every formatting rule can be tested on plain data.
"""

from __future__ import annotations

_CONTACT_TYPES = {
    "email_contact_method": "email",
    "phone_contact_method": "phone",
    "sms_contact_method": "sms",
}


def split_name(name: str) -> tuple[str, str]:
    """PagerDuty stores one `name`; first token is the first name, the rest the last name."""
    parts = (name or "").split()
    if not parts:
        return "", ""
    return parts[0], " ".join(parts[1:])


def format_contact_methods(methods: list[dict]) -> dict[str, list[str]]:
    """Group email/phone/SMS addresses; phone numbers get a +country prefix when known."""
    out: dict[str, list[str]] = {"email": [], "phone": [], "sms": []}
    for method in methods or []:
        kind = _CONTACT_TYPES.get(method.get("type", ""))
        address = method.get("address")
        if not kind or not address:
            continue
        country = method.get("country_code")
        if kind in ("phone", "sms") and country:
            address = f"+{country} {address}"
        if address not in out[kind]:
            out[kind].append(address)
    return out


def shape_person(user: dict, until: str | None) -> dict:
    first, last = split_name(user.get("name", ""))
    return {
        "first_name": first,
        "last_name": last,
        "email": user.get("email"),
        "until": until,
        "contact_methods": format_contact_methods(user.get("contact_methods", [])),
    }


def shape_oncall_levels(oncalls: list[dict]) -> list[dict]:
    """Group /oncalls entries by escalation level (ascending), one entry per user per level."""
    levels: dict[int, dict[str, dict]] = {}
    for entry in oncalls:
        user = entry.get("user") or {}
        level = entry.get("escalation_level", 0)
        people = levels.setdefault(level, {})
        if user.get("id") not in people:
            people[user.get("id")] = shape_person(user, entry.get("end"))
    return [{"level": level, "on_call": list(people.values())} for level, people in sorted(levels.items())]


def incident_summary(inc: dict) -> dict:
    """The fields an agent needs to talk about an incident in a list.

    "Acknowledged" follows the incident status, not the acknowledgements list: an
    acknowledgement can time out and the incident goes back to triggered while the
    old acknowledgement is still listed.
    """
    status = inc.get("status")
    service = inc.get("service") or {}
    acked = []
    if status == "acknowledged":
        acked = [{"name": (a.get("acknowledger") or {}).get("summary"), "at": a.get("at")}
                 for a in inc.get("acknowledgements") or []]
    return {
        "id": inc.get("id"),
        "number": inc.get("incident_number"),
        "title": inc.get("title"),
        "status": status,
        "urgency": inc.get("urgency"),
        "priority": (inc.get("priority") or {}).get("summary"),
        "service": {"id": service.get("id"), "name": service.get("summary")},
        "created_at": inc.get("created_at"),
        "assigned_to": [(a.get("assignee") or {}).get("summary") for a in inc.get("assignments") or []],
        "acknowledged_by": acked,
    }


def shape_alert(alert: dict) -> dict:
    """An alert plus the payload the monitoring tool sent (PagerDuty's only 'telemetry')."""
    body = alert.get("body") or {}
    return {
        "id": alert.get("id"),
        "status": alert.get("status"),
        "severity": alert.get("severity"),
        "created_at": alert.get("created_at"),
        "summary": alert.get("summary"),
        "details": body.get("details"),
    }


def extract_links(alerts: list[dict]) -> list[dict]:
    """Links the monitoring tool attached (dashboards, runbooks, log searches), once per URL."""
    links: list[dict] = []
    seen: set[str] = set()
    for alert in alerts:
        for ctx in (alert.get("body") or {}).get("contexts") or []:
            href = ctx.get("href")
            if ctx.get("type") != "link" or not href or href in seen:
                continue
            seen.add(href)
            links.append({"text": ctx.get("text") or href, "href": href, "source_alert_id": alert.get("id")})
    return links
